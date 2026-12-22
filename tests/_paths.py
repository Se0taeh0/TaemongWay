"""Put the project folders on sys.path; imported first by every test."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / d) for d in ('tests', '.', 'core', 'setup_wizard')]
