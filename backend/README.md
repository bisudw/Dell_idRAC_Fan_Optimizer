# FanControl backend

Dell R720 intelligent fan controller (Python).

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .[dev]
.\.venv\Scripts\python -m fancontrol --config config.example.toml
```