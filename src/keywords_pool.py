import re

# Rotating high-RPM, USA-adaptable visual niches across Bilibili (zh), Rutube (ru), and Niconico (ja)
BILIBILI_KEYWORDS = [
    ("旧房改造", "Home Renovation"),
    ("老物件修复", "Restoration"),
    ("汽车精洗", "Car Detailing"),
    ("手工木工", "Woodworking"),
    ("户外美食", "Outdoor Cooking"),
    ("荒野建房", "Survival & Building"),
    ("科技小制作", "Science & Engineering"),
    ("深度清洁", "Deep Cleaning"),
    ("数码拆解评测", "Gadgets & Tech Tests"),
    ("手工皮具艺术", "Crafts & Art"),
    ("农村小院改造", "Home & Garden"),
    ("修车日常", "Car Repair"),
]

RUTUBE_KEYWORDS = [
    ("ремонт квартиры", "Home Renovation"),
    ("детейлинг авто", "Car Detailing"),
    ("реставрация старых вещей", "Restoration"),
    ("столярка своими руками", "Woodworking"),
    ("готовка на природе", "Outdoor Cooking"),
    ("строительство дома своими руками", "DIY Building"),
    ("научные эксперименты", "Science & Engineering"),
    ("ремонт автомобилей", "Car Repair"),
    ("выживание в лесу", "Travel & Survival"),
    ("обзор гаджетов", "Gadgets & Tech Tests"),
    ("глубокая уборка", "Deep Cleaning"),
    ("ручная работа поделки", "Crafts & Art"),
]

NICONICO_KEYWORDS = [
    ("DIY 木工", "Woodworking"),
    ("修復 レストア", "Restoration"),
    ("料理 アウトドア", "Outdoor Cooking"),
    ("科学 実験", "Science & Engineering"),
    ("洗車 コーティング", "Car Detailing"),
    ("古民家 リフォーム", "Home Renovation"),
    ("ガジェット レビュー", "Gadgets & Tech Tests"),
    ("キャンプ サバイバル", "Travel & Survival"),
    ("ハンドメイド 制作", "Crafts & Art"),
    ("車 整備", "Car Repair"),
    ("掃除 片付け", "Deep Cleaning"),
    ("フィットネス ヨガ", "Fitness & Yoga"),
]

# Auto-reject non-monetizable / compilation / recap / gaming / foreign reupload titles
EXCLUDED_CONTENT_RE = re.compile(
    r"(电影解说|影视解说|动漫解说|追剧|剧集|影视|盘点|混剪|新番|番剧|新闻联播|时政|政治|游戏实况|王者荣耀|和平精英|原神|英雄联盟|绝地求生|录播|直播切片|搬运|熟肉|中字|双语字幕|俄国|俄罗斯小伙|老外|德米特里|"
    r"обзор фильма|пересказ|новости|политика|летсплей|стрим|прохождение|майнкрафт|"
    r"実況|ゆっくり|VOICEROID|ゲーム|ニュース|政治|アニメ|切り抜き|配信アーカイブ|転載|翻訳)",
    re.IGNORECASE,
)
