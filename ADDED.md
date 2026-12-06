# Everything this project installs or changes outside this folder

Removal: delete this folder, then undo each line below.

| Date | Item | Where | Remove with |
|---|---|---|---|
| 2026-12-04 | ESP-IDF release/v6.1 (~0.75 GB source) | `~/esp/esp-idf`, `~/esp/py313bin`, logs in `~/esp/*.log` | `rm -rf ~/esp` |
| 2026-12-04 | ESP-IDF toolchains + Python 3.13 env | `~/.espressif` | `rm -rf ~/.espressif` |
| 2026-12-04 | System packages for the firmware build | dnf: cmake, ninja-build, ccache, python3.13, gcc | `sudo dnf remove cmake ninja-build ccache python3.13 gcc` (gcc may be wanted elsewhere) |
