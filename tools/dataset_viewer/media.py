"""Bounded KVDB slices and a small, locked PyAV reader cache."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import io
from pathlib import Path
import threading

import av


@dataclass(frozen=True)
class VideoRef:
    path: Path
    offset: int = 0
    length: int | None = None
    start: float = 0.0


class FileSlice(io.RawIOBase):
    def __init__(self, path, offset, length):
        super().__init__()
        self.file = open(path, 'rb')
        self.offset, self.length, self.position = offset, length, 0

    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.position

    def seek(self, offset, whence=0):
        base = {0: 0, 1: self.position, 2: self.length}.get(whence)
        if base is None or base + offset < 0:
            raise ValueError('Invalid video slice seek')
        self.position = min(base + offset, self.length)
        return self.position

    def read(self, size=-1):
        remaining = self.length - self.position
        size = remaining if size is None or size < 0 else min(size, remaining)
        self.file.seek(self.offset + self.position)
        data = self.file.read(size)
        self.position += len(data)
        return data

    def readinto(self, target):
        data = self.read(len(target))
        target[:len(data)] = data
        return len(data)

    def close(self):
        if not self.closed:
            self.file.close()
        super().close()


def jpeg(frame):
    # MJPEG is part of the already-required PyAV/FFmpeg build; no Pillow needed.
    encoder = av.CodecContext.create('mjpeg', 'w')
    width = min(frame.width, 960)
    width -= width % 2
    height = max(2, round(frame.height * width / frame.width / 2) * 2)
    encoder.width, encoder.height = width, height
    encoder.pix_fmt = 'yuvj420p'
    image = frame.reformat(width=width, height=height, format='yuvj420p')
    return b''.join(bytes(packet) for packet in [*encoder.encode(image), *encoder.encode(None)])


class VideoCache:
    def __init__(self, capacity=6):
        self.capacity = capacity
        self.readers = OrderedDict()
        self.lock = threading.RLock()

    def _close(self, value):
        container, source = value
        container.close()
        if isinstance(source, FileSlice): source.close()

    def close(self):
        with self.lock:
            while self.readers:
                self._close(self.readers.popitem(last=False)[1])

    def frame(self, ref: VideoRef, seconds: float, index: int | None = None):
        stat = ref.path.stat()
        key = (str(ref.path), ref.offset, ref.length, stat.st_size, stat.st_mtime_ns)
        with self.lock:
            value = self.readers.pop(key, None)
            if value is None:
                if len(self.readers) >= self.capacity:
                    self._close(self.readers.popitem(last=False)[1])
                source = (FileSlice(ref.path, ref.offset, ref.length)
                          if ref.length is not None else str(ref.path))
                try:
                    container = av.open(source)
                    container.streams.video[0].thread_type = 'NONE'
                except Exception:
                    if isinstance(source, FileSlice): source.close()
                    raise
                value = (container, source)
            self.readers[key] = value
            container = value[0]
            stream = container.streams.video[0]
            rate = float(stream.average_rate or stream.base_rate or 30)
            start = float((stream.start_time or 0) * stream.time_base)
            target = ref.start + seconds if index is None else start + index / rate
            if target < start - 1e-5 or (index is not None and stream.frames and index >= stream.frames):
                raise ValueError('Referenced frame is outside the video')
            container.seek(max(0, int(target / stream.time_base)), stream=stream, backward=True)
            previous = None
            selected = None
            for frame in container.decode(stream):
                if frame.time is None: continue
                if frame.time >= target - 1e-6:
                    selected = (previous if previous is not None and
                                abs(previous.time - target) < abs(frame.time - target) else frame)
                    break
                previous = frame
            selected = selected or previous
            if selected is None or abs(selected.time - target) > max(0.05, 0.55 / rate):
                raise ValueError(f'No video frame near timestamp {target:.4f}s')
            return jpeg(selected)
