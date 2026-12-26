# Prowlarr

Finds volumes and chapters on your Prowlarr torrent indexers and has a torrent client download them. Mount the
client's download folder in Panel at the same path (read-only is enough).

| Client | Address | Sign-in | Category |
|---|---|---|---|
| qBittorrent 4.1+ | web interface, e.g. `http://qbittorrent:8080` | user name and password | category |
| Transmission 3+ | `http://transmission:9091` | optional | label |
| Deluge 2 | web interface, e.g. `http://deluge:8112` | password | label, with the Label plugin |
| rTorrent | XML-RPC over HTTP, e.g. `http://rtorrent/RPC2` or ruTorrent's `plugins/httprpc/action.php` | optional | `custom1` (ruTorrent label) |
