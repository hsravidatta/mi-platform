import os

os.environ.setdefault("MI_ACCESS_SOURCE", "file")    # unit tests use config/access.yaml, not the database
# the AWX emulator keeps state in a file: tests use their own, never a running lab's
os.environ["AWX_EMU_STATE"] = os.path.join(__import__("tempfile").gettempdir(), f"awx-emulator-test-{os.getpid()}.json")
