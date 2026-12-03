from collectors.base import Disabled


class Fonbet(Disabled):
    def __init__(self) -> None:
        super().__init__("fonbet", "Сбор OddsPapi отключён; прежние котировки доступны в архиве")
