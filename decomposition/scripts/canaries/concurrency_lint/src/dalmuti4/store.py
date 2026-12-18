
class Repo:
    def upsert_deadline(self, deadline: "Deadline") -> None:
        self._conn.execute(
            "INSERT INTO deadlines (game_id, game_version) VALUES (%s, %s) "
            "ON CONFLICT (game_id) DO UPDATE SET game_version = "
            "EXCLUDED.game_version")

    def clear_deadline(self, game_id: str) -> None:
        self._conn.execute("DELETE FROM deadlines WHERE game_id = %s")

    def take_slot(self, deadline: "Deadline") -> bool:
        cur = self._conn.execute(
            "UPDATE deadlines SET reminders_sent = %s "
            "WHERE game_id = %s AND game_version = %s")
        return cur.rowcount > 0
