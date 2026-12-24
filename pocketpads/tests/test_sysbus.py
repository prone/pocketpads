"""sysbus.py: every call midi.py makes packs into a valid D-Bus message, and answers come back as plain values.
Needs jeepney; talks to no bus."""
import os
import sys
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), ".."))
try:
    import jeepney
except ImportError:
    print("SYSBUS SKIPPED: jeepney is not installed"); sys.exit(0)
from jeepney import Parser, new_error, new_method_return
import sysbus as d

sent = []
class Conn:
    answer = ("", ())
    error = None
    def send_and_get_reply(self, msg, timeout=None):
        got = Parser().feed(msg.serialise(serial=len(sent) + 1))[0]       # through the wire format and back
        sent.append((got, timeout))
        if self.error:
            return new_error(got, self.error, "s", ("because",))
        sig, body = self.answer
        return Parser().feed(new_method_return(got, sig or None, body).serialise(serial=1))[0]
bus = d.SystemBus.__new__(d.SystemBus); bus.conn = conn = Conn()
def iface(name): return d.Interface(bus.get_object("org.bluez", "/org/bluez/hci0"), name)
def body(): return sent[-1][0].body

ad = iface("org.bluez.Adapter1")
ad.SetDiscoveryFilter({"Transport": "le", "UUIDs": ["03b8"]}, timeout=5)
assert body() == ({"Transport": ("s", "le"), "UUIDs": ("as", ["03b8"])},) and sent[-1][1] == 5
ad.StartDiscovery(timeout=5); assert body() == ()
iface("org.freedesktop.DBus.Properties").Set("org.bluez.Device1", "Trusted", d.Boolean(True), timeout=5)
assert body() == ("org.bluez.Device1", "Trusted", ("b", True))
ch = iface("org.bluez.GattCharacteristic1")
ch.WriteValue(d.Array([d.Byte(b) for b in b"\x01\xff"], signature="y"), {"type": "command"}, timeout=5)
assert bytes(body()[0]) == b"\x01\xff" and body()[1] == {"type": ("s", "command")}
conn.answer = ("a{oa{sa{sv}}}", ({"/a": {"org.bluez.Device1": {"Connected": ("b", True), "UUIDs": ("as", ["x"]), "RSSI": ("n", -40)}}},))
assert iface("org.freedesktop.DBus.ObjectManager").GetManagedObjects(timeout=5) == {
    "/a": {"org.bluez.Device1": {"Connected": True, "UUIDs": ["x"], "RSSI": -40}}}
# a file descriptor is handed over once, and is then ours to close
r, w = os.pipe()
from jeepney.fds import FileDescriptor
fd, mtu = d._plain("AcquireNotify", (FileDescriptor(r), 185)); assert fd.take() == r and mtu == 185
os.write(w, b"hi"); assert os.read(r, 2) == b"hi"; os.close(r); os.close(w)
conn.error = "org.bluez.Error.Failed"
try: ad.StartDiscovery(); assert 0
except d.DBusException as e: assert str(e) == "org.bluez.Error.Failed: because"
print("ALL SYSBUS OK")
