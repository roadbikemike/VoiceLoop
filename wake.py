"""Kept so the old command still works:  .venv/bin/python wake.py
The voice loop now lives in voiceloop/frontends/headset.py (see README "Architecture")."""
from voiceloop.frontends.headset import main

if __name__ == "__main__":
    main()
