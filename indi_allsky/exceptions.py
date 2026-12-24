
class TimeOutException(Exception):
    pass


class CalibrationNotFound(Exception):
    pass


class TemperatureException(Exception):
    pass


class IndiServerException(Exception):
    pass


class CameraException(Exception):
    pass


class TimelapseException(Exception):
    pass


class ConfigSaveException(Exception):
    pass


class RestoreConflict(ConfigSaveException):
    def __init__(self, fields):
        self.fields = sorted(fields)
        super().__init__("Restore conflicts with reviewed settings: " + ", ".join(self.fields))


class BadImage(Exception):
    pass


class KeogramMismatchException(Exception):
    pass


class ConnectionFailure(Exception):
    pass


class NotFound(Exception):
    pass


class BackupFailure(Exception):
    pass


class BinModeException(Exception):
    pass
