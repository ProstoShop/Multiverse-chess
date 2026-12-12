from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from pathlib import Path
import os
import json
import secrets
import threading
import time
import random

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "index.html"
HOST = "0.0.0.0"
# Render and other hosts provide the listening port through PORT.
PORT = int(os.environ.get("PORT", "8000"))

rooms = {}
rooms_lock = threading.RLock()
ROOM_IDLE_SECONDS = 180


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
                room["last_seen"].pop("b", None)
                room["state"] = initial_state(room["state"].get("ver", 0) + 1)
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
        "rematchId": 0
    }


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

        if parsed.path == "/":
            self.serve_index()
            return
        if parsed.path == "/api/rooms":
            clean_rooms()
            with rooms_lock:
                result = [
                    {"id": rid, "name": room["name"],
                     "players": 2 if room["guest_token"] else 1}
                    for rid, room in rooms.items()
                ]
            self.send_json(200, {"rooms": result})
            return
        if parsed.path == "/api/state":
            room_id = parse_qs(parsed.query).get("room", [""])[0]
            clean_rooms()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"})
                    return
                room["last_seen"][role] = time.time()
                result = dict(room["state"])
                result["playerCount"] = 2 if room["guest_token"] else 1
                result["roomName"] = room["name"]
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
                    "name": name,
                    "host_token": token,
                    "guest_token": None,
                    "created": time.time(),
                    "last_seen": {"w": time.time()},
                    "state": initial_state(),
                    "rematch_votes": {"w": False, "b": False},
                    "mines_by_role": {"w": [], "b": []},
                    "reflect_by_role": {"w": False, "b": False}
                }
            self.send_json(201, {"id": room_id, "token": token, "role": "w", "name": name})
            return

        if parsed.path == "/api/join":
            clean_rooms()
            room_id = str(data.get("id", "")).strip()
            with rooms_lock:
                room = rooms.get(room_id)
                if not room:
                    self.send_json(404, {"error": "Комната не найдена"})
                    return
                if room["guest_token"] is not None:
                    self.send_json(409, {"error": "Комната уже заполнена"})
                    return
                token = secrets.token_urlsafe(24)
                room["guest_token"] = token
                room["last_seen"]["b"] = time.time()
                room["state"]["ver"] += 1
                self.send_json(200, {"id": room_id, "token": token, "role": "b", "name": room["name"]})
            return

        if parsed.path == "/api/state":
            room_id = parse_qs(parsed.query).get("room", [""])[0]
            clean_rooms()
            with rooms_lock:
                room, role = self.get_room_and_role(room_id)
                if not room or not role:
                    self.send_json(404 if not room else 403, {"error": "Комната или подключение не найдены"})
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
                    "cloneTimers", "forcedMove", "lastMove", "pieceReverts", "sideSwap",
                    "mahoragaState", "nueTraps", "deathMarks", "spatialTraps", "pendingPossession", "sukunaMegumiFusion", "gameOver", "winner", "log", "ban", "fx", "emj"
                }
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
                state["ver"] += 1
                room["last_seen"][role] = time.time()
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
                    ids = ["thanos", "stark", "gojo", "dio", "sukuna", "kira", "vergil", "naruto", "goku", "vader", "hakari", "naoya", "yuta", "doom", "aizen", "madara", "saitama", "luffy", "lelouch", "alucard", "makima", "escanor", "asta", "yoriichi", "mob", "megumi", "mahito", "rimuru", "kratos", "invincible", "omniman", "conquest", "thragg", "battlebeast", "angstrom", "atom_eve", "heimdall"]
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
                    room["last_seen"].pop("b", None)
                    room["state"] = initial_state(room["state"].get("ver", 0) + 1)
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
