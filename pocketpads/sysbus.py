"""The few things midi.py asks of the `dbus` module, done with jeepney (pure Python, MIT), for systems that have
Linux's Bluetooth service but no dbus module for our Python: TrimUI's own system. KNULLI has the real one.

Only what is used is here: calls with a timeout, properties as plain values, and file descriptors. A bus belongs to
one thread at a time, as in midi.py."""
from jeepney import DBusAddress, MessageType, new_method_call
from jeepney.io.blocking import open_dbus_connection

# What each call we make takes, in D-Bus's notation; a call that is not listed takes nothing.
TAKES = {"AcquireNotify": "a{sv}", "AcquireWrite": "a{sv}", "WriteValue": "aya{sv}", "SetDiscoveryFilter": "a{sv}",
         "Set": "ssv", "Get": "ss", "RemoveDevice": "o"}


class DBusException(Exception):
    pass


Boolean, Byte = bool, int


def Array(items, signature=None):
    return list(items)


def _variant(v):
    """A plain value with its type, as D-Bus wants it inside a{sv}."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, str):
        return ("s", v)
    if isinstance(v, int):
        return ("n" if -32768 <= v < 32768 else "i", v)
    if isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
        return ("as", list(v))
    raise TypeError("no D-Bus type for %r" % (v,))


def _arg(sig, v):
    if sig == "v":
        return _variant(v)
    if sig == "a{sv}":
        return {k: _variant(x) for k, x in v.items()}
    return bytes(v) if sig == "ay" else v


SPLIT = {"a{sv}": ["a{sv}"], "aya{sv}": ["ay", "a{sv}"], "ssv": ["s", "s", "v"], "ss": ["s", "s"], "o": ["o"]}


class _Fd:
    """A file descriptor from the bus; take() hands it over, as dbus.types.UnixFd does."""

    def __init__(self, fd):
        self.fd = fd

    def take(self):
        return self.fd.to_raw_fd()


def _plain(method, body):
    if method == "GetManagedObjects":           # {path: {interface: {property: (type, value)}}}
        return {path: {name: {k: v[1] for k, v in props.items()} for name, props in ifs.items()}
                for path, ifs in body[0].items()}
    if method == "Get":
        return body[0][1]
    out = tuple(_Fd(v) if hasattr(v, "to_raw_fd") else v for v in body)
    return None if not out else out[0] if len(out) == 1 else out


class SystemBus:
    def __init__(self, private=True):
        self.conn = open_dbus_connection(bus="SYSTEM", enable_fds=True)

    def get_object(self, service, path):
        return (self, service, path)

    def close(self):
        self.conn.close()


class Interface:
    def __init__(self, obj, name):
        self._bus, service, path = obj
        self._to = DBusAddress(path, bus_name=service, interface=name)

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)

        def call(*args, timeout=25):
            sig = TAKES.get(method)
            body = tuple(_arg(s, a) for s, a in zip(SPLIT[sig], args)) if sig else ()
            try:
                reply = self._bus.conn.send_and_get_reply(new_method_call(self._to, method, sig, body), timeout=timeout)
            except TimeoutError:
                raise DBusException("no answer to %s in %d s" % (method, timeout))
            if reply.header.message_type == MessageType.error:
                name = [v for k, v in reply.header.fields.items() if k.name == "error_name"]
                raise DBusException("%s: %s" % (name[0] if name else "error", reply.body[0] if reply.body else ""))
            return _plain(method, reply.body)
        return call
