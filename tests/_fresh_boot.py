"""pytest plugin: pretend the host booted five seconds ago.

``time.monotonic()`` (and the asyncio loop clock built on it) counts from an
arbitrary point — on Linux, roughly boot. Code that uses ``0.0`` as a "never"
sentinel on that clock misbehaves on a freshly booted host or container. CI
runs the suite a second time with ``-p _fresh_boot`` to keep that covered.
"""
import time

_real = time.monotonic
_offset = _real() - 5.0
time.monotonic = lambda: _real() - _offset
