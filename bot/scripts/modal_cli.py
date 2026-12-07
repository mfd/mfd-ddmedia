"""Run Modal using the project's single private env file."""
from pathlib import Path
import os
import sys
from dotenv import dotenv_values
root=Path(__file__).resolve().parents[2]
os.environ.update({k:v for k,v in dotenv_values(root/'secrets.env',interpolate=False).items() if v is not None})
os.execv(str(root/'services/modal/venv/bin/modal'), ['modal',*sys.argv[1:]])
