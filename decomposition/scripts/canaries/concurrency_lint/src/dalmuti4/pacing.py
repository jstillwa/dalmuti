
class Scheduler:
    def _send_reminder(self, work, repo):
        repo.upsert_deadline(work.deadline)
        if not repo.take_slot(work.deadline):
            return
        self.reminder_sink(work.record, work.deadline.awaiting_seat)

    def _escalate(self, work, repo):
        repo.clear_deadline(work.record.game_id)
        repo.commit_turn(work.record, work.record.version, None, ())
