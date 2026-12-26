"""
Logging system
"""

import logging
from datetime import datetime

from big_remote_play import paths


class Logger:
    """Log manager"""

    def __init__(self, name="big-remoteplay", force_new=False):
        self.name = name
        self.logger = logging.getLogger(name)

        if force_new:
            for h in self.logger.handlers[:]:
                self.logger.removeHandler(h)
                h.close()

        # Log directory
        self.log_dir = paths.LOG_DIR
        self.log_dir.mkdir(parents=True, exist_ok=True)

        # Log file
        log_file = self.log_dir / f"{name}_{datetime.now().astimezone().strftime('%Y%m%d')}.log"

        # One pair of handlers per logger, however many Logger() are made. The
        # level, which set_verbose changes, is theirs too.
        if not self.logger.handlers:
            self.logger.setLevel(logging.DEBUG if force_new else logging.INFO)
            formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            fh = logging.FileHandler(log_file)
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(formatter)
            ch = logging.StreamHandler()
            ch.setLevel(logging.DEBUG if force_new else logging.INFO)
            ch.setFormatter(formatter)
            self.logger.addHandler(fh)
            self.logger.addHandler(ch)
        # Credentials must never reach a log file or the terminal, whichever
        # module formats the message. See private_network/redaction.py.
        from big_remote_play.private_network.redaction import install_log_redaction

        install_log_redaction(self.logger)

    def info(self, message):
        """Log info"""
        self.logger.info(message)

    def warning(self, message):
        """Log warning"""
        self.logger.warning(message)

    def error(self, message):
        """Log error"""
        self.logger.error(message)

    def debug(self, message):
        """Log debug"""
        self.logger.debug(message)

    def set_verbose(self, enabled):
        """Enables/disables verbose mode"""
        if enabled:
            self.logger.setLevel(logging.DEBUG)
        else:
            self.logger.setLevel(logging.INFO)

    def clear_old_logs(self):
        """Remove every log file; the next record starts a new one."""
        try:
            for f in self.log_dir.glob("*.log"):
                f.unlink()
        except OSError:
            pass
        for handler in self.logger.handlers:
            if isinstance(handler, logging.FileHandler):
                handler.close()  # it still held the deleted file, and opens a new one when needed
