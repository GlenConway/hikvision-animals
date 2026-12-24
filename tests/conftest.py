import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["CAMERAS"] = "Garage 1=http://127.0.0.1:1, Garage 2=http://127.0.0.1:2"
os.environ["CAMERA_PASSWORD"] = "secret"
