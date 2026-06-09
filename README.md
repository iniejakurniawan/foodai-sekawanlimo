# Food AI - Restoran Nulla (Rezza, Murni, Dian, Dhita, Gloria / Sekawan Limo)

Sistem Chatbot Telegram untuk pemesanan makanan berbasis Deterministic State Machine dan algoritma Reinforcement Learning (Contextual Bandit).

## Persyaratan Sistem
- Python 3.10 atau lebih baru
- Akun Telegram
- API Key OpenRouter

## Cara Instalasi
1. Clone repository ini.
2. Buat virtual environment dan aktifkan: `python -m venv venv`
3. Install library yang dibutuhkan: `pip install python-telegram-bot openai python-dotenv`
4. Buat file `.env` di root folder dan isi dengan TELEGRAM_TOKEN & OPENROUTER_API_KEY