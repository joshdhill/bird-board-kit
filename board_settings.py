"""Reads settings.ini (next to this file) for the bird board.

Edit settings.ini, not this file. The board picks up changes within a few
seconds; the server's port needs a restart of the board server.
"""
import configparser
import os

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "settings.ini")


def load():
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    try:
        cp.read(PATH, encoding="utf-8")
    except configparser.Error:
        pass

    def get(section, key, default=""):
        try:
            value = cp.get(section, key, fallback=default)
        except configparser.Error:
            value = default
        return (value or default).strip()

    def number(section, key):
        try:
            return float(get(section, key))
        except ValueError:
            return None

    def whole(section, key, default):
        try:
            return int(get(section, key) or default)
        except ValueError:
            return default

    folder = get("birdnet", "folder")
    return {
        "place": get("board", "place", "My backyard"),
        "lat": number("board", "latitude"),
        "lon": number("board", "longitude"),
        "timezone": get("board", "timezone"),
        "units": (get("board", "temperature", "F")[:1] or "F").upper(),
        "port": whole("board", "port", 8099),
        "birdnet_folder": os.path.expanduser(folder) if folder else "",
        "birdnet_port": whole("birdnet", "port", 8080),
        "start_cmd": get("birdnet", "start_command"),
        "stop_cmd": get("birdnet", "stop_command"),
    }


S = load()
