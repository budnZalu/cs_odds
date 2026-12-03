from collectors.base import Disabled


class Pinnacle(Disabled):
    def __init__(self) -> None:
        super().__init__("pinnacle", "Сбор OddsPapi отключён; прежние котировки доступны в архиве")
