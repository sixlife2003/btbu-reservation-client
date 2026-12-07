"""Compatible desktop entry point; importing creates no windows or network traffic."""
from btbu_reserve.ui import (APP_DIR, CONFIG_PATH, LOG_DIR, build_request_from_values, ReservationGUI, main)

if __name__ == "__main__":
    main()
