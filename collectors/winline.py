from collectors.base import Disabled


class Winline(Disabled):
    def __init__(self) -> None:
        super().__init__("winline", "Документированный бесплатный фид CS2 не подтверждён")
