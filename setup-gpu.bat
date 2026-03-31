@echo off
chcp 65001 >nul
echo.
echo ═══════════════════════════════════════════════════════════════════════════
echo AI Clipper - GPU Setup for RTX 3050 4GB (CUDA 12.1)
echo ═══════════════════════════════════════════════════════════════════════════
echo.

:: Check if Python is installed
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python tidak ditemukan! Install Python 3.10+ dari https://python.org
    pause
    exit /b 1
)

echo [INFO] Python version:
python --version
echo.

:: Check if venv exists
if exist "venv\Scripts\activate.bat" (
    echo [INFO] Virtual environment sudah ada, menggunakan yang ada...
) else (
    echo [STEP 1] Membuat virtual environment...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Gagal membuat virtual environment!
        pause
        exit /b 1
    )
    echo [OK] Virtual environment berhasil dibuat!
)

echo.
echo [STEP 2] Activating virtual environment...
call venv\Scripts\activate.bat

echo.
echo [STEP 3] Upgrading pip...
python -m pip install --upgrade pip

echo.
echo ═══════════════════════════════════════════════════════════════════════════
echo [STEP 4] Installing PyTorch with CUDA 12.1 support...
echo ═══════════════════════════════════════════════════════════════════════════
echo.
echo [INFO] Ini akan download ~2-3GB, mohon tunggu...
echo.

pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu121

if errorlevel 1 (
    echo.
    echo [ERROR] Gagal install PyTorch dengan CUDA!
    echo [FALLBACK] Mencoba CUDA 12.4...
    pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu124
    
    if errorlevel 1 (
        echo [ERROR] Gagal install PyTorch! Coba install manual:
        echo pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu121
        pause
        exit /b 1
    )
)

echo.
echo [OK] PyTorch berhasil diinstall!

echo.
echo [STEP 5] Installing other requirements...
pip install -r requirements.txt

if errorlevel 1 (
    echo [ERROR] Gagal install requirements!
    pause
    exit /b 1
)

echo.
echo ═══════════════════════════════════════════════════════════════════════════
echo [STEP 6] Verifying CUDA installation...
echo ═══════════════════════════════════════════════════════════════════════════
echo.

python -c "import torch; print(f'PyTorch version: {torch.__version__}'); print(f'CUDA available: {torch.cuda.is_available()}'); print(f'CUDA version: {torch.version.cuda if torch.cuda.is_available() else \"N/A\"}'); print(f'GPU: {torch.cuda.get_device_name(0) if torch.cuda.is_available() else \"No GPU detected\"}')"

if errorlevel 1 (
    echo [WARNING] CUDA verification failed. Pastikan NVIDIA driver sudah terinstall!
)

echo.
echo ═══════════════════════════════════════════════════════════════════════════
echo [STEP 7] Checking .env configuration...
echo ═══════════════════════════════════════════════════════════════════════════
echo.

if not exist ".env" (
    echo [WARNING] File .env tidak ditemukan!
    echo [INFO] Copy dari .env.example...
    copy .env.example .env >nul
    echo [OK] File .env dibuat. Jangan lupa isi GEMINI_API_KEY!
) else (
    echo [OK] File .env sudah ada.
)

echo.
echo ═══════════════════════════════════════════════════════════════════════════
echo SETUP SELESAI!
echo ═══════════════════════════════════════════════════════════════════════════
echo.
echo Langkah selanjutnya:
echo 1. Edit file .env dan isi GEMINI_API_KEY dengan API key dari https://aistudio.google.com/apikey
echo 2. Jalankan aplikasi dengan:
echo    cd backend
echo    python app.py
echo 3. Buka browser di http://localhost:5000
echo.
echo Tips untuk RTX 3050 4GB:
echo - Konfigurasi sudah dioptimalkan untuk GPU Anda
echo - FASTER_WHISPER_MODEL=large-v3 (bisa pakai model large!)
echo - WHISPER_MODEL=medium (aman untuk 4GB)
echo.
pause