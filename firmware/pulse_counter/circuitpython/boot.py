# Enable the second USB CDC port (usb_cdc.data) for the hil-pulse protocol,
# keeping the console/REPL on the first.
import usb_cdc

usb_cdc.enable(console=True, data=True)
