"""Non-blocking Visualizer names alongside the Hub's authoritative peer IDs."""
import json
import threading
from time import perf_counter

from .qarvtk_host_runtime import DeviceSelection, VisualizerMcp


class VisualizerReceiverCatalog:
    """Read the local UI catalog off the render thread; never create a receiver."""
    def __init__(self, client_factory=VisualizerMcp, clock=perf_counter):
        self._client_factory, self._clock = client_factory, clock
        self._client = None
        self._lock = threading.Lock()
        self._result = None
        self._running = False
        self._next_poll = 0.
        self._updated = None
        self._rows = None
        self._known_names = {}

    @staticmethod
    def read_rows(result):
        data = result.get("structuredContent")
        if not isinstance(data, dict):
            data = next((json.loads(item["text"]) for item in result.get("content", [])
                         if item.get("type") == "text"), None)
        if not isinstance(data, dict) or not isinstance(data.get("receivers"), list):
            raise ValueError("Invalid Visualizer receiver catalog")
        if len(data["receivers"]) > 4096:
            raise ValueError("Too many Visualizer receivers")
        rows = {}
        for row in data["receivers"]:
            key = str(row.get("peer_id", "")).replace("-", "").lower()
            name = row.get("name")
            if DeviceSelection.valid_id(key) and isinstance(name, str) and name.strip():
                rows[key] = name[:1024]
        return rows

    def _read(self):
        try:
            if self._client is None:
                self._client = self._client_factory()
            rows = self.read_rows(self._client.call("viz_receiver_list", {}))
            result = (True, rows, self._clock())
        except Exception:
            # The SDK list remains usable if the optional local endpoint is
            # disabled, closes, or times out. Do not change its settings.
            self._client = None
            result = (False, None, self._clock())
        with self._lock:
            self._result = result
            self._running = False
            self._next_poll = result[2] + (1. if result[0] else 5.)

    def tick(self):
        now = self._clock()
        with self._lock:
            if self._result is not None:
                success, rows, at = self._result
                self._result = None
                if success:
                    self._rows, self._updated = rows, at
                    self._known_names.update(rows)
            if self._running or now < self._next_poll:
                return
            self._running = True
        threading.Thread(target=self._read, daemon=True, name="ParaView receiver catalog").start()

    def merge(self, snapshot):
        """Local slot names can differ from the SDK's original display name."""
        if self._rows is None or self._updated is None or self._clock() - self._updated > 8.:
            return snapshot
        peers = []
        for original in snapshot.get("peers", []):
            peer = dict(original)
            key = peer.get("id")
            if peer.get("category") == "visualizer" and key in self._known_names:
                peer["name"] = self._rows.get(key, self._known_names[key])
                if key not in self._rows:
                    peer.update(available=False, presence="Removed")
            peers.append(peer)
        return dict(snapshot, peers=peers)
