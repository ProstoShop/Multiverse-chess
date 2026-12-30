from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from pathlib import Path
import os
import json
import secrets
import threading
import time
import random
import mimetypes
from datetime import datetime, timezone

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "index.html"
HOST = "0.0.0.0"
# Render and other hosts provide the listening port through PORT.
PORT = int(os.environ.get("PORT", "8000"))

rooms = {}
rooms_lock = threading.RLock()
ROOM_IDLE_SECONDS = 60

def online_count():
    now = time.time()
    with rooms_lock:
        return sum(1 for room in rooms.values() for role in ("w", "b") if now - room.get("last_seen", {}).get(role, 0) < ROOM_IDLE_SECONDS)

def clean_rooms():
    """Remove rooms whose players have stopped polling the server."""
    now = time.time()
    with rooms_lock:
        expired = []
        for room_id, room in rooms.items():
            host_alive = now - room["last_seen"].get("w", room["created"]) < ROOM_IDLE_SECONDS
            guest_alive = (
                room["guest_token"] is not None
                and now - room["last_seen"].get("b", room["created"]) < ROOM_IDLE_SECONDS
            )
            if not host_alive:
                expired.append(room_id)
                continue
            if room["guest_token"] is not None and not guest_alive:
                room["guest_token"] = None
                room["guest_user"] = None; room["guest_name"] = ""
                room["last_seen"].pop("b", None)
                room["state"] = initial_state(room["state"].get("ver", 0) + 1)
                room["clock_ms"] = {"w": 600000, "b": 600000}; room["clock_updated_at"] = None; room["draw_offer"] = None
                room["higuruma_private"] = None
                room["rematch_votes"] = {"w": False, "b": False}
                room["mines_by_role"] = {"w": [], "b": []}
                room["reflect_by_role"] = {"w": False, "b": False}
        for room_id in expired:
            rooms.pop(room_id, None)


def initial_state(version=0):
    return {
        "ver": version,
        "play": False,
        "board": "rnbqkbnrpppppppp................................PPPPPPPPRNBQKBNR",
        "prevBoard": "rnbqkbnrpppppppp................................PPPPPPPPRNBQKBNR",
        "turn": "w",
        "castlingRights": {"wK": True, "wQ": True, "bK": True, "bQ": True},
        "extraTurns": 0,
        "wId": "",
        "bId": "",
        "web": {},
        "shd": {},
        "skipCount": 0,
        "skipCol": "",
        "stonesW": [1, 0, 0, 0, 0, 0],
        "stonesB": [1, 0, 0, 0, 0, 0],
        "gameOver": False,
        "winner": "",
        "log": "",
        "ban": "",
        "fx": "",
        "emj": "",
        "cloneTimers": {},
        "forcedMove": None,
        "lastMove": None,
        "pieceReverts": {},
        "sideSwap": False,
        "mahoragaState": {"w":{"active":False,"adapt":0,"lock":0,"lives":0,"age":0},"b":{"active":False,"adapt":0,"lock":0,"lives":0,"age":0}},
        "nueTraps": {"w":{},"b":{}},
        "deathMarks": {"w":None,"b":None},
        "spatialTraps": {"w":None,"b":None},
        "pendingPossession": {"color":"","until":0},
        "sukunaMegumiFusion": False,
        "confiscatedTurns": {"w": 0, "b": 0},
        "confiscatedSlots": {"w": [], "b": []},
        "higurumaSwordReady": {"w": False, "b": False},
        "higurumaEvent": None,
        "rematchId": 0
    }


def resolve_higuruma_round(room, timed_out=False):
    court = room.get("higuruma_private")
    if not court or court.get("status") != "active":
        return
    choices = court.setdefault("choices", {})
    for role in ("w", "b"):
        if role not in choices:
            choices[role] = random.choice(("confirm", "deny", "uncertain"))
    owner = court["ownerRole"]
    opponent = "b" if owner == "w" else "w"
    hit = choices.get(owner) == choices.get(opponent)
    if hit:
        court["hits"] += 1
    else:
        court["misses"] += 1
    state = room["state"]
    event = {"id": secrets.token_hex(8), "type": "round", "ownerRole": owner,
             "hit": hit, "hits": court["hits"], "misses": court["misses"], "round": court["round"]}
    if court["hits"] >= 3:
        court["status"] = "success"
        state.setdefault("confiscatedTurns", {"w": 0, "b": 0})
        state.setdefault("confiscatedSlots", {"w": [], "b": []})
        state.setdefault("higurumaSwordReady", {"w": False, "b": False})
        state["confiscatedTurns"][opponent] = 5
        state["confiscatedSlots"][opponent] = sorted(random.sample([0, 1, 2, 3], 2))
        state["higurumaSwordReady"][owner] = True
        event["type"] = "success"
        event["confiscatedSlots"] = list(state["confiscatedSlots"][opponent])
    elif court["misses"] >= 5:
        court["status"] = "failed"
        court["refund"] = court["hits"] == 2
        event["type"] = "failed"
        event["refund"] = court["refund"]
    else:
        court["round"] += 1
        court["deadline"] = time.time() + 10
        court["choices"] = {}
        court["submitted"] = {"w": False, "b": False}
    state["higurumaEvent"] = event
    state["ver"] += 1


def resolve_higuruma_timeout(room):
    court = room.get("higuruma_private")
    if court and court.get("status") == "active" and time.time() >= court.get("deadline", 0):
        resolve_higuruma_round(room, timed_out=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "MultiverseChessSpecial/1.0"

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 2_000_000:
                return {}
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def get_room_and_role(self, room_id):
        token = self.headers.get("X-Player-Token", "")
        room = rooms.get(room_id)
        if not room:
            return None, None
        if secrets.compare_digest(token, room["host_token"]):
            return room, "w"
        guest_token = room["guest_token"]
        if guest_token and secrets.compare_digest(token, guest_token):
            return room, "b"
        return room, None

    def do_GET(self):
        parsed = urlparse(self.path)

        # Lightweight health check used by hosting platforms.
        if parsed.path == "/healthz":
            self.send_json(200, {"ok": True})
            return

        if parsed.path == "/api/doomsday/config":
            # Official opening: 6 January 2027, 00:00 Europe/Stockholm (UTC+1).
            start_text = os.environ.get("DOOMSDAY_START_AT", "2027-01-06T00:00:00+01:00")
            try:
                start_dt = datetime.fromisoformat(start_text)
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                start_dt = datetime.fromisoformat("2027-01-06T00:00:00+01:00")
            now_dt = datetime.now(timezone.utc)
            test_override = os.environ.get("DOOMSDAY_TEST_MODE", "1").lower()
            mode = "TEST" if test_override == "1" or (test_override == "auto" and now_dt < start_dt.astimezone(timezone.utc)) else "LIVE"
            if test_override == "0": mode = "LIVE"
            self.send_json(200, {"event": "DOOMSDAY", "startAt": start_dt.isoformat(), "startTimestamp": start_dt.timestamp(), "serverNow": now_dt.timestamp(), "mode": mode, "official": now_dt >= start_dt.astimezone(timezone.utc)})
            return

        if parsed.path.startswith("/assets/"):
            asset_name = Path(parsed.path).name
            asset_path = BASE_DIR / "assets" / asset_name
            if not asset_path.is_file() or asset_path.parent.resolve() != (BASE_DIR / "assets").resolve():
                self.send_error(404); return
            payload = asset_path.read_bytes()
            content_type = mimetypes.guess_type(str(asset_path))[0] or "application/octet-stream"
            # Browsers use byte-range requests for reliable MP4 playback and seeking.
            range_header = self.headers.get("Range", "")
            if range_header.startswith("bytes="):
                try:
                    spec = range_header[6:].split(",", 1)[0].strip()
                    first, sep, last = spec.partition("-")
                    if not first:
                        suffix = int(last)
                        start = max(0, len(payload) - suffix)
                        end = len(payload) - 1
                    else:
                        start = int(first)
                        end = int(last) if sep and last else len(payload) - 1
                    if start < 0 or end < start or start >= len(payload):
                        raise ValueError("unsatisfiable range")
                    end = min(end, len(payload) - 1)
                    chunk = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.end_headers(); self.wfile.write(chunk)
                    return
                except (ValueError, IndexError):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(payload)}")
                    self.end_headers()
                    return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers(); self.wfile.write(payload)
            return

        if parsed.path == "/":
            self.serve_index()
            return
        if parsed.path == "/api/rooms":
            clean_rooms()
            with rooms_lock:
                result = [
                    {"id": rid, "name": room["name"],
                     "players": 2 if room["guest_token"] else 1,
                     "host": room.get("host_name", "Игрок"),
                     "guest": room.get("guest_name", "")}
                    for rid, room in rooms.items()
                ]
            self.send_json(200, {"rooms": result, "online": online_count()})
            return
        if parsed.path == "/api/state":
            room_id = parse_qs(parsed.query).get("room", [""])[0]
            clean_rooms()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"})
                    return
                now = time.time()
                room["last_seen"][role] = now
                resolve_higuruma_timeout(room)
                state = room["state"]
                if state.get("play") and not state.get("gameOver") and room.get("clock_updated_at") is not None:
                    if room.get("clock_updated_at") is not None:
                        elapsed = max(0, int((now - room["clock_updated_at"]) * 1000))
                        active_color = state.get("turn", "w")
                        active = ("b" if active_color == "w" else "w") if state.get("sideSwap") else active_color
                        clocks = room.setdefault("clock_ms", {"w": 600000, "b": 600000})
                        clocks[active] = max(0, int(clocks.get(active, 600000)) - elapsed)
                        room["clock_updated_at"] = now
                        if clocks[active] <= 0:
                            state["gameOver"] = True
                            winning_role = "b" if active == "w" else "w"
                            state["winner"] = ("b" if winning_role == "w" else "w") if state.get("sideSwap") else winning_role
                            state["log"] = ("Игрок 1" if active == "w" else "Игрок 2") + " проиграл по времени."
                            state["ver"] += 1
                            room["clock_updated_at"] = None
                offer = room.get("draw_offer")
                if offer and now - offer.get("at", now) > 30:
                    room["draw_offer"] = None
                result = dict(state)
                private_court = room.get("higuruma_private")
                if private_court:
                    result["higurumaCourt"] = {k: private_court.get(k) for k in ("status", "ownerRole", "round", "hits", "misses", "deadline", "submitted", "refund")}
                else:
                    result["higurumaCourt"] = None
                result["playerCount"] = 2 if room["guest_token"] else 1
                result["roomName"] = room["name"]
                result["hostName"] = room.get("host_name", "Игрок")
                result["guestName"] = room.get("guest_name", "")
                result["clocks"] = dict(room.get("clock_ms", {"w": 600000, "b": 600000}))
                result["drawOffer"] = room.get("draw_offer")
                result["rematchVotes"] = dict(room["rematch_votes"])
                result["myMines"] = list(room["mines_by_role"][role])
                result["myReflect"] = bool(room["reflect_by_role"][role])
            self.send_json(200, result)
            return

        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        data = self.read_json()

        if parsed.path == "/api/create":
            clean_rooms()
            name = str(data.get("name", "Комната")).strip()[:32] or "Комната"
            room_id = secrets.token_urlsafe(5).replace("-", "").replace("_", "")[:7].upper()
            token = secrets.token_urlsafe(24)
            with rooms_lock:
                while room_id in rooms:
                    room_id = secrets.token_urlsafe(5).replace("-", "").replace("_", "")[:7].upper()
                rooms[room_id] = {
                    "name": name, "host_token": token, "host_name": "Игрок " + secrets.token_hex(2).upper(),
                    "guest_name": "", "guest_token": None, "created": time.time(),
                    "last_seen": {"w": time.time()}, "state": initial_state(),
                    "rematch_votes": {"w": False, "b": False},
                    "mines_by_role": {"w": [], "b": []},
                    "reflect_by_role": {"w": False, "b": False},
                    "draw_offer": None, "draw_cooldown": {"w": 0, "b": 0},
                    "clock_ms": {"w": 600000, "b": 600000}, "clock_updated_at": None
                }
            self.send_json(201, {"id": room_id, "token": token, "role": "w", "name": name})
            return

        if parsed.path == "/api/join":
            clean_rooms()
            room_id = str(data.get("id", "")).strip()
            with rooms_lock:
                room = rooms.get(room_id)
                if not room:
                    self.send_json(404, {"error": "Комната не найдена"}); return
                if room["guest_token"] is not None:
                    self.send_json(409, {"error": "Комната уже заполнена"}); return
                token = secrets.token_urlsafe(24)
                room["guest_name"] = "Игрок " + secrets.token_hex(2).upper()
                room["guest_token"] = token
                room["last_seen"]["b"] = time.time()
                room["state"]["ver"] += 1
                self.send_json(200, {"id": room_id, "token": token, "role": "b", "name": room["name"]})
            return

        if parsed.path == "/api/start-clock":
            room_id = str(data.get("id", "")).strip()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"}); return
                if room["state"].get("play") and not room["state"].get("gameOver") and room.get("clock_updated_at") is None:
                    room["clock_ms"] = {"w": 600000, "b": 600000}
                    room["clock_updated_at"] = time.time()
                    room["state"]["ver"] += 1
            self.send_json(200, {"ok": True}); return

        if parsed.path == "/api/draw":
            room_id = str(data.get("id", "")).strip()
            action = str(data.get("action", "offer"))
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"}); return
                state = room["state"]
                if state.get("gameOver") or not state.get("play"):
                    self.send_json(409, {"error": "Партия уже завершена"}); return
                offer = room.get("draw_offer")
                if action == "offer":
                    now = time.time()
                    if offer and now - offer.get("at", now) <= 30:
                        self.send_json(409, {"error": "Предложение ничьей уже ожидает ответа"}); return
                    if now < room.setdefault("draw_cooldown", {"w": 0, "b": 0}).get(role, 0):
                        self.send_json(429, {"error": "Подожди немного перед следующим предложением ничьей"}); return
                    room["draw_offer"] = {"from": role, "at": now}
                    room["draw_cooldown"][role] = now + 30
                elif action == "accept":
                    if not offer or offer.get("from") == role:
                        self.send_json(409, {"error": "Нет предложения соперника"}); return
                    state["gameOver"] = True; state["winner"] = "draw"
                    state["log"] = "🤝 Игроки согласились на ничью."
                    room["draw_offer"] = None; room["clock_updated_at"] = None
                elif action == "decline":
                    if not offer or offer.get("from") == role:
                        self.send_json(409, {"error": "Нет предложения соперника"}); return
                    room["draw_offer"] = None
                else:
                    self.send_json(400, {"error": "Неизвестное действие"}); return
                state["ver"] += 1; room["last_seen"][role] = time.time()
            self.send_json(200, {"ok": True}); return

        if parsed.path == "/api/resign":
            room_id = str(data.get("id", "")).strip()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"}); return
                state = room["state"]
                if not state.get("gameOver"):
                    state["gameOver"] = True
                    winning_role = "b" if role == "w" else "w"
                    state["winner"] = ("b" if winning_role == "w" else "w") if state.get("sideSwap") else winning_role
                    state["log"] = ("Игрок 1" if role == "w" else "Игрок 2") + " сдался."
                    room["draw_offer"] = None; room["clock_updated_at"] = None; state["ver"] += 1
                room["last_seen"][role] = time.time()
            self.send_json(200, {"ok": True}); return

        if parsed.path == "/api/higuruma/start":
            room_id = str(data.get("id", "")).strip()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"}); return
                state = room["state"]
                char_id = state.get("wId" if role == "w" else "bId")
                if char_id != "higuruma":
                    self.send_json(403, {"error": "Расширение территории доступно только Хигуруме"}); return
                if state.get("turn") != role or state.get("gameOver"):
                    self.send_json(409, {"error": "Суд можно открыть только в свой ход"}); return
                old = room.get("higuruma_private")
                if old and old.get("status") == "active":
                    self.send_json(409, {"error": "Суд уже идёт"}); return
                if old and old.get("status") == "success":
                    self.send_json(409, {"error": "Приговор уже вынесен в этой партии"}); return
                room["higuruma_private"] = {"status": "active", "ownerRole": role, "round": 1,
                    "hits": 0, "misses": 0, "deadline": time.time() + 10,
                    "choices": {}, "submitted": {"w": False, "b": False}, "refund": False}
                room["state"]["higurumaEvent"] = {"id": secrets.token_hex(8), "type": "start", "ownerRole": role}
                room["state"]["ver"] += 1
                room["last_seen"][role] = time.time()
            self.send_json(200, {"ok": True}); return

        if parsed.path == "/api/higuruma/choice":
            room_id = str(data.get("id", "")).strip()
            choice = str(data.get("choice", ""))
            round_no = data.get("round")
            if choice not in ("confirm", "deny", "uncertain"):
                self.send_json(400, {"error": "Неизвестный вариант ответа"}); return
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"}); return
                resolve_higuruma_timeout(room)
                court = room.get("higuruma_private")
                if not court or court.get("status") != "active":
                    self.send_json(409, {"error": "Суд сейчас не принимает ответы"}); return
                if round_no != court.get("round"):
                    self.send_json(409, {"error": "Раунд уже сменился. Обнови выбор"}); return
                if court["submitted"].get(role):
                    self.send_json(409, {"error": "Твой выбор уже принят"}); return
                court["choices"][role] = choice
                court["submitted"][role] = True
                if court["submitted"].get("w") and court["submitted"].get("b"):
                    resolve_higuruma_round(room)
                room["state"]["ver"] += 1
                room["last_seen"][role] = time.time()
            self.send_json(200, {"ok": True}); return

        if parsed.path == "/api/state":
            room_id = parse_qs(parsed.query).get("room", [""])[0]
            clean_rooms()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"})
                    return
                active_court = room.get("higuruma_private")
                if active_court and active_court.get("status") == "active":
                    current_state = room["state"]
                    if data.get("board", current_state.get("board")) != current_state.get("board") or data.get("turn", current_state.get("turn")) != current_state.get("turn") or data.get("abilityCast"):
                        self.send_json(409, {"error": "Пока идёт Суд Хигурумы, ходы и способности заблокированы"})
                        return
                # Client sends only game-state fields; server keeps room identity private.
                # A concealed reflection is resolved on the server: the opponent's next
                # ability is discarded before its board/state mutation can be committed.
                opponent_role = "b" if role == "w" else "w"
                if data.get("abilityCast") and room["reflect_by_role"].get(opponent_role):
                    room["reflect_by_role"][opponent_role] = False
                    state = room["state"]
                    actor_color = ("w" if role == "w" else "b")
                    if state.get("sideSwap"):
                        actor_color = "b" if actor_color == "w" else "w"
                    # Cancel the incoming mutation and make the reflection strike
                    # the caster's strongest non-king piece.
                    board_now = list(state.get("board", "." * 64))
                    values = {"p": 1, "n": 3, "b": 3, "r": 5, "q": 9}
                    candidates = [i for i, piece in enumerate(board_now)
                                  if piece != "." and (piece.isupper() if actor_color == "w" else piece.islower())
                                  and piece.lower() != "k"]
                    if candidates:
                        victim = max(candidates, key=lambda i: values.get(board_now[i].lower(), 0))
                        board_now[victim] = "."
                        state["board"] = "".join(board_now)
                        state["prevBoard"] = state["board"]
                        for map_name in ("cloneTimers", "pieceReverts", "web", "shd"):
                            state.get(map_name, {}).pop(str(victim), None)
                            state.get(map_name, {}).pop(victim, None)
                    state["turn"] = "b" if actor_color == "w" else "w"
                    state["extraTurns"] = 0
                    state["log"] = "🪞 Отражение Хеймдаля! Способность отменена, а сильнейшая фигура самого атакующего уничтожена!"
                    state["ban"] = "ОТРАЖЕНИЕ СУДЬБЫ!"
                    state["fx"] = "fx-gojo"
                    state["emj"] = "🪞"
                    state["ver"] += 1
                    room["last_seen"][role] = time.time()
                    self.send_json(200, {"ok": True, "reflected": True})
                    return

                state = room["state"]
                allowed = {
                    "play", "board", "prevBoard", "turn", "extraTurns", "wId", "bId",
                    "web", "shd", "skipCount", "skipCol", "stonesW", "stonesB",
                    "cloneTimers", "forcedMove", "lastMove", "pieceReverts", "sideSwap", "castlingRights",
                    "mahoragaState", "nueTraps", "deathMarks", "spatialTraps", "pendingPossession", "sukunaMegumiFusion", "confiscatedTurns", "confiscatedSlots", "higurumaSwordReady", "gameOver", "winner", "log", "ban", "fx", "emj"
                }
                was_over = bool(state.get("gameOver"))
                old_board = state.get("board", "")
                new_board = data.get("board", old_board)
                mine_log = ""
                mine_king_winner = None
                mine_hit_positions = []
                if isinstance(new_board, str) and len(new_board) == 64 and new_board != old_board:
                    # Detect a moved piece landing on the opponent's hidden mine.
                    sources = [i for i in range(64) if old_board[i] != "." and new_board[i] != old_board[i]]
                    destinations = [i for i in range(64) if new_board[i] != "." and old_board[i] != new_board[i]]
                    enemy_mines = set(room["mines_by_role"].get(opponent_role, []))
                    used_dest = set()
                    chars = list(new_board)
                    for src in sources:
                        piece = old_board[src]
                        dest = next((d for d in destinations if d not in used_dest and new_board[d] == piece and old_board[d] != piece), None)
                        if dest is not None and dest in enemy_mines:
                            chars[dest] = "."
                            used_dest.add(dest)
                            mine_hit_positions.append(dest)
                            room["mines_by_role"][opponent_role].remove(dest)
                            mine_log = "💥 Скрытая мина сработала! Перемещённая фигура уничтожена."
                            if piece.lower() == "k":
                                mine_king_winner = "b" if piece.isupper() else "w"
                    new_board = "".join(chars)
                    data["board"] = new_board
                if data.get("play") is False:
                    room["higuruma_private"] = None
                old_turn = state.get("turn", "w")
                old_side_swap = bool(state.get("sideSwap"))
                incoming_turn = data.get("turn", old_turn)
                incoming_side_swap = bool(data.get("sideSwap", old_side_swap))
                old_active_role = ("b" if old_turn == "w" else "w") if old_side_swap else old_turn
                incoming_active_role = ("b" if incoming_turn == "w" else "w") if incoming_side_swap else incoming_turn
                flag_winner = None
                now = time.time()
                if data.get("play") and not state.get("play"):
                    room["clock_ms"] = {"w": 600000, "b": 600000}
                    room["clock_updated_at"] = None
                    room["draw_offer"] = None
                elif incoming_active_role != old_active_role:
                    last_tick = room.get("clock_updated_at")
                    if last_tick is not None and not state.get("gameOver"):
                        elapsed_ms = max(0, int((now - last_tick) * 1000))
                        clocks = room.setdefault("clock_ms", {"w": 600000, "b": 600000})
                        clocks[old_active_role] = max(0, int(clocks.get(old_active_role, 600000)) - elapsed_ms)
                        if clocks[old_active_role] <= 0:
                            winning_role = "b" if old_active_role == "w" else "w"
                            flag_winner = ("b" if winning_role == "w" else "w") if old_side_swap else winning_role
                    room["clock_updated_at"] = now if not state.get("gameOver") else None
                    room["draw_offer"] = None
                if incoming_turn != old_turn:
                    turns_left = state.setdefault("confiscatedTurns", {"w": 0, "b": 0})
                    slots = state.setdefault("confiscatedSlots", {"w": [], "b": []})
                    if turns_left.get(old_turn, 0) > 0:
                        turns_left[old_turn] = max(0, int(turns_left[old_turn]) - 1)
                        if turns_left[old_turn] == 0:
                            slots[old_turn] = []
                for key in allowed:
                    if key in data:
                        state[key] = data[key]
                if mine_log:
                    state["log"] = mine_log
                    for hit in mine_hit_positions:
                        for map_name in ("cloneTimers", "pieceReverts", "web", "shd"):
                            state.get(map_name, {}).pop(str(hit), None)
                            state.get(map_name, {}).pop(hit, None)
                if mine_king_winner:
                    state["gameOver"] = True
                    state["winner"] = mine_king_winner
                if flag_winner:
                    state["board"] = old_board
                    state["prevBoard"] = old_board
                    state["turn"] = old_turn
                    state["sideSwap"] = old_side_swap
                    state["gameOver"] = True
                    state["winner"] = flag_winner
                    state["log"] = ("Белые" if old_turn == "w" else "Чёрные") + " проиграли по времени."
                state["ver"] += 1
                room["last_seen"][role] = time.time()
                if state.get("gameOver"):
                    room["clock_updated_at"] = None
                    room["draw_offer"] = None
            self.send_json(200, {"ok": True})
            return

        if parsed.path == "/api/rematch":
            room_id = str(data.get("id", "")).strip()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"})
                    return
                if not room["state"].get("gameOver"):
                    self.send_json(409, {"error": "Реванш доступен только после завершения партии"})
                    return
                room["rematch_votes"][role] = True
                votes = dict(room["rematch_votes"])
                if votes["w"] and votes["b"]:
                    old_id = int(room["state"].get("rematchId", 0))
                    ids = ["thanos", "stark", "gojo", "dio", "sukuna", "kira", "vergil", "naruto", "goku", "vader", "hakari", "naoya", "yuta", "doom", "aizen", "madara", "saitama", "luffy", "lelouch", "alucard", "makima", "escanor", "asta", "yoriichi", "mob", "megumi", "mahito", "rimuru", "kratos", "invincible", "omniman", "conquest", "thragg", "battlebeast", "angstrom", "atom_eve", "heimdall", "higuruma"]
                    def roll():
                        return "chiklentosik" if random.random() < 0.01 else random.choice(ids)
                    w_id = roll(); b_id = roll()
                    attempts = 0
                    while (b_id == w_id or ((w_id == "megumi" and b_id == "sukuna") or (w_id == "sukuna" and b_id == "megumi")) and random.random() >= 0.10) and attempts < 200:
                        w_id = roll(); b_id = roll(); attempts += 1
                    new_state = initial_state(room["state"].get("ver", 0) + 1)
                    new_state.update({"play": True, "wId": w_id, "bId": b_id,
                                      "log": "🔄 Оба игрока согласились на реванш! Новые персонажи выбраны сервером.",
                                      "rematchId": old_id + 1})
                    room["state"] = new_state
                    room["clock_ms"] = {"w": 600000, "b": 600000}; room["clock_updated_at"] = None; room["draw_offer"] = None
                    room["higuruma_private"] = None
                    room["rematch_votes"] = {"w": False, "b": False}
                    room["mines_by_role"] = {"w": [], "b": []}
                    room["reflect_by_role"] = {"w": False, "b": False}
                    votes = dict(room["rematch_votes"])
                else:
                    # Make the first vote visible to both clients on their next poll.
                    room["state"]["ver"] += 1
                room["last_seen"][role] = time.time()
            self.send_json(200, {"ok": True, "votes": votes, "started": bool(room["state"].get("play") and not room["state"].get("gameOver"))})
            return

        if parsed.path == "/api/mine":
            room_id = str(data.get("id", "")).strip()
            pos = data.get("pos")
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"})
                    return
                if not isinstance(pos, int) or pos < 0 or pos >= 64 or room["state"].get("board", "")[pos] != ".":
                    self.send_json(400, {"error": "Для мины нужна свободная клетка"})
                    return
                if pos in room["mines_by_role"][role]:
                    self.send_json(409, {"error": "На этой клетке уже есть ваша мина"})
                    return
                room["mines_by_role"][role].append(pos)
                room["state"]["ver"] += 1
                room["last_seen"][role] = time.time()
            self.send_json(200, {"ok": True})
            return

        if parsed.path == "/api/reflect":
            room_id = str(data.get("id", "")).strip()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"})
                    return
                room["reflect_by_role"][role] = True
                room["state"]["ver"] += 1
                room["last_seen"][role] = time.time()
            self.send_json(200, {"ok": True})
            return

        if parsed.path == "/api/leave":
            room_id = str(data.get("id", "")).strip()
            token = self.headers.get("X-Player-Token", "") or str(data.get("token", ""))
            with rooms_lock:
                room = rooms.get(room_id)
                if not room:
                    self.send_json(200, {"ok": True})
                    return
                if token and secrets.compare_digest(token, room["host_token"]):
                    rooms.pop(room_id, None)
                elif room["guest_token"] and token and secrets.compare_digest(token, room["guest_token"]):
                    room["guest_token"] = None
                    room["guest_user"] = None; room["guest_name"] = ""
                    room["last_seen"].pop("b", None)
                    room["state"] = initial_state(room["state"].get("ver", 0) + 1)
                    room["clock_ms"] = {"w": 600000, "b": 600000}; room["clock_updated_at"] = None; room["draw_offer"] = None
                    room["rematch_votes"] = {"w": False, "b": False}
                    room["mines_by_role"] = {"w": [], "b": []}
                    room["reflect_by_role"] = {"w": False, "b": False}
                else:
                    self.send_json(403, {"error": "Нет доступа к этой комнате"})
                    return
            self.send_json(200, {"ok": True})
            return

        self.send_error(404)

    def serve_index(self):
        try:
            content = INDEX_FILE.read_bytes()
        except OSError:
            self.send_error(500, "Не удалось открыть index.html рядом с server.py")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, fmt, *args):
        # Keep terminal readable: log only errors and non-poll requests.
        if args and str(args[0]).startswith('"GET /api/state'):
            return
        super().log_message(fmt, *args)


if __name__ == "__main__":
    if not INDEX_FILE.is_file():
        raise SystemExit("ОШИБКА: рядом с server.py не найден index.html: " + str(INDEX_FILE))

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    print("==============================================")
    print(" ШАХМАТЫ МУЛЬТИВСЕЛЕННОЙ — SPECIAL EDITION")
    print(" Сервер запущен.")
    print(f" Локальный адрес: http://127.0.0.1:{PORT}")
    print(f" Слушаем интерфейс {HOST}, порт {PORT}")
    print("==============================================")
    try:
        Server((HOST, PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\\nСервер остановлен.")
