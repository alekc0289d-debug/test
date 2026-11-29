"""Serverdagi test savollari bazasi — to'g'ri javoblar hech qachon brauzerga yuborilmaydi."""

QUIZ_TOPICS = [
    {
        "id": "math",
        "icon": "📐",
        "title": "Matematika (Algebra va Geometriya)",
        "max_points": 20,
        "questions": [
            {
                "q": "Kvadrat tenglama x² - 5x + 6 = 0 ning ildizlari yig'indisi nechaga teng?",
                "options": ["5", "-5", "6", "-6"],
                "correct": 0,
                "explain": "Viyet teoremasiga ko'ra x₁ + x₂ = -b/a = 5.",
            },
            {
                "q": "To'g'ri burchakli uchburchakning katetlari 6 sm va 8 sm. Gipotenuzani toping.",
                "options": ["12 sm", "10 sm", "14 sm", "48 sm"],
                "correct": 1,
                "explain": "Pifagor teoremasi: √(6² + 8²) = √100 = 10 sm.",
            },
            {
                "q": "2⁵ · 2⁻² ifodaning qiymatini hisoblang.",
                "options": ["4", "8", "16", "6"],
                "correct": 1,
                "explain": "Asoslari bir xil darajalar ko'paytirilganda ko'rsatkichlar qo'shiladi: 2^(5-2) = 2³ = 8.",
            },
            {
                "q": "Doiraning radiusi R = 5 bo'lsa, uning yuzi nechaga teng? (π bilan)",
                "options": ["10π", "25π", "5π", "50π"],
                "correct": 1,
                "explain": "Doira yuzi S = πR² = π · 5² = 25π.",
            },
            {
                "q": "Arifmetik progressiyada a₁ = 3, d = 4. a₅ ni toping.",
                "options": ["15", "19", "23", "16"],
                "correct": 1,
                "explain": "a₅ = a₁ + 4d = 3 + 4·4 = 19.",
            },
        ],
    },
    {
        "id": "physics",
        "icon": "⚡",
        "title": "Fizika",
        "max_points": 20,
        "questions": [
            {
                "q": "Elektr tok kuchining Xalqaro tizim (SI) dagi o'lchov birligi nima?",
                "options": ["Volt (V)", "Amper (A)", "Om (Ω)", "Vatt (W)"],
                "correct": 1,
                "explain": "Tok kuchi Amper (A) da o'lchanadi.",
            },
            {
                "q": "Om qonunining zanjir bir qismi uchun formulasi qaysi?",
                "options": ["I = U · R", "I = U / R", "U = I / R", "R = I · U"],
                "correct": 1,
                "explain": "I = U / R.",
            },
            {
                "q": "Jism 72 km/soat tezlik bilan harakatlanmoqda. Bu m/s da qancha?",
                "options": ["10 m/s", "20 m/s", "25 m/s", "36 m/s"],
                "correct": 1,
                "explain": "72 / 3.6 = 20 m/s.",
            },
            {
                "q": "Massasi 4 kg bo'lgan jismga ta'sir etuvchi og'irlik kuchini toping (g ≈ 10 m/s²).",
                "options": ["4 N", "40 N", "0.4 N", "400 N"],
                "correct": 1,
                "explain": "F = m · g = 4 · 10 = 40 N.",
            },
            {
                "q": "Quvvatning o'lchov birligi nima?",
                "options": ["Joul", "Nyuton", "Vatt", "Paskal"],
                "correct": 2,
                "explain": "Quvvat Vatt (W) da o'lchanadi.",
            },
        ],
    },
    {
        "id": "english",
        "icon": "🇬🇧",
        "title": "Ingliz tili",
        "max_points": 20,
        "questions": [
            {
                "q": "Choose the correct form: She ___ to school every day.",
                "options": ["go", "goes", "going", "gone"],
                "correct": 1,
                "explain": "Present Simple: She -> goes.",
            },
            {
                "q": "What is the past simple of 'buy'?",
                "options": ["buyed", "bought", "brought", "built"],
                "correct": 1,
                "explain": "buy — bought — bought.",
            },
            {
                "q": "Complete: If it rains tomorrow, we ___ at home.",
                "options": ["stay", "stayed", "will stay", "would stay"],
                "correct": 2,
                "explain": "First Conditional: If + Present Simple, ... will + V1.",
            },
            {
                "q": "Which word is an antonym of 'ancient'?",
                "options": ["old", "modern", "historic", "heavy"],
                "correct": 1,
                "explain": "ancient (qadimiy) — modern (zamonaviy).",
            },
            {
                "q": "Choose the correct preposition: I am good ___ mathematics.",
                "options": ["in", "on", "at", "for"],
                "correct": 2,
                "explain": "'good at' — biror fanda mohir bo'lish.",
            },
        ],
    },
    {
        "id": "uzbek",
        "icon": "📖",
        "title": "Ona tili va adabiyot",
        "max_points": 20,
        "questions": [
            {
                "q": "Alisher Navoiyning 'Xamsa' asari nechta dostondan iborat?",
                "options": ["3 ta", "4 ta", "5 ta", "7 ta"],
                "correct": 2,
                "explain": "'Xamsa' 5 dostondan iborat.",
            },
            {
                "q": "O'zbek tilida nechta kelishik mavjud?",
                "options": ["5 ta", "6 ta", "7 ta", "8 ta"],
                "correct": 1,
                "explain": "6 ta kelishik mavjud.",
            },
            {
                "q": "'O'tkan kunlar' romanining muallifi kim?",
                "options": ["Cho'lpon", "Abdulla Qodiriy", "Oybek", "G'afur G'ulom"],
                "correct": 1,
                "explain": "Muallifi — Abdulla Qodiriy.",
            },
            {
                "q": "Qaysi gapda sifatlovchi aniqlovchi bor?",
                "options": [
                    "Qish keldi.",
                    "Oppoq qor yog'di.",
                    "Dars boshlandi.",
                    "U tez yugurdi.",
                ],
                "correct": 1,
                "explain": "'Oppoq' so'zi 'qor' otini sifatlayapti.",
            },
            {
                "q": "'Boburnoma' asari qaysi tilda yozilgan?",
                "options": [
                    "Fors tilida",
                    "Arab tilida",
                    "Eski o'zbek (chig'atoy) tilida",
                    "Usmonli turk tilida",
                ],
                "correct": 2,
                "explain": "Eski o'zbek (chig'atoy) tilida yozilgan.",
            },
        ],
    },
    {
        "id": "history",
        "icon": "🏛",
        "title": "Tarix",
        "max_points": 20,
        "questions": [
            {
                "q": "Amir Temur qaysi yili tavallud topgan?",
                "options": ["1336-yil", "1370-yil", "1405-yil", "1340-yil"],
                "correct": 0,
                "explain": "Amir Temur 1336-yil 9-aprelda tug'ilgan.",
            },
            {
                "q": "Mirzo Ulug'bekning mashhur astronomik jadvali qanday nomlanadi?",
                "options": [
                    "Ziji Jadidi Ko'ragoniy",
                    "Qonuni Mas'udiy",
                    "Kitob al-Jabr",
                    "Shohnoma",
                ],
                "correct": 0,
                "explain": "'Ziji Jadidi Ko'ragoniy'.",
            },
            {
                "q": "O'zbekiston Respublikasi Konstitutsiyasi qachon qabul qilingan?",
                "options": [
                    "1991-yil 1-sentabr",
                    "1992-yil 8-dekabr",
                    "1991-yil 18-noyabr",
                    "1993-yil 2-iyul",
                ],
                "correct": 1,
                "explain": "1992-yil 8-dekabrda qabul qilingan.",
            },
            {
                "q": "Buyuk Ipak yo'lining shakllanishi qaysi davrga borib taqaladi?",
                "options": ["Mil. avv. II asr", "Milodiy V asr", "IX asr", "XIII asr"],
                "correct": 0,
                "explain": "Miloddan avvalgi II asr.",
            },
            {
                "q": "Ikkinchi jahon urushi nechanchi yillarda bo'lib o'tgan?",
                "options": ["1914–1918", "1939–1945", "1941–1945", "1936–1942"],
                "correct": 1,
                "explain": "1939–1945-yillarda bo'lib o'tgan.",
            },
        ],
    },
    {
        "id": "cs",
        "icon": "💻",
        "title": "Informatika",
        "max_points": 20,
        "questions": [
            {
                "q": "1 Bayt necha bitga teng?",
                "options": ["4 bit", "8 bit", "16 bit", "1024 bit"],
                "correct": 1,
                "explain": "1 bayt = 8 bit.",
            },
            {
                "q": "Python dasturlash tilida ro'yxat (list) qaysi qavslar bilan yoziladi?",
                "options": ["()", "{}", "[]", "<>"],
                "correct": 2,
                "explain": "Kvadrat qavslar [] bilan yoziladi.",
            },
            {
                "q": "Ikkilik sanoq sistemasidagi 1010 soni o'nlik sanoq sistemasida nechaga teng?",
                "options": ["8", "10", "12", "14"],
                "correct": 1,
                "explain": "1·8 + 0·4 + 1·2 + 0·1 = 10.",
            },
            {
                "q": "Veb-sahifaning tuzilishini belgilaydigan belgilash tili qaysi?",
                "options": ["HTML", "HTTP", "FTP", "SQL"],
                "correct": 0,
                "explain": "HTML (HyperText Markup Language).",
            },
            {
                "q": "CPU qisqartmasining ma'nosi nima?",
                "options": [
                    "Central Processing Unit",
                    "Computer Personal Unit",
                    "Central Program Utility",
                    "Core Power Unit",
                ],
                "correct": 0,
                "explain": "Central Processing Unit.",
            },
        ],
    },
]

TOPICS_BY_ID = {t["id"]: t for t in QUIZ_TOPICS}
