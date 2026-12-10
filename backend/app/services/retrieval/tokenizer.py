"""Chinese BM25 tokenizer with stopwords filtering and enterprise domain dictionary."""

import re

import jieba

DOMAIN_TERMS = (
    "S1",
    "S2",
    "差旅补贴",
    "住宿标准",
    "业务招待",
    "办公用品",
    "培训报销",
    "报销材料",
    "出差天数",
    "住宿晚数",
    "一线城市",
    "二线城市",
    "技术样例",
    "pgvector",
    "pg_search",
)

STOPWORDS = frozenset(
    {
        "的",
        "了",
        "在",
        "是",
        "我",
        "有",
        "和",
        "就",
        "不",
        "人",
        "都",
        "一",
        "一个",
        "上",
        "也",
        "很",
        "到",
        "说",
        "要",
        "去",
        "你",
        "会",
        "着",
        "没有",
        "看",
        "好",
        "自己",
        "这",
        "那",
        "关于",
        "以及",
        "或者",
        "如果",
        "因为",
        "所以",
        "但是",
        "可以",
        "需要",
        "进行",
        "相关",
        "请问",
        "一下",
        "帮我",
        "如何",
        "怎么",
        "什么",
        "哪些",
        "多少",
        "吗",
        "呢",
        "啊",
        "吧",
        "呀",
    }
)

_DICT_INITIALIZED = False


def _ensure_dictionary() -> None:
    global _DICT_INITIALIZED
    if _DICT_INITIALIZED:
        return
    for term in DOMAIN_TERMS:
        jieba.add_word(term)
        jieba.add_word(term.lower())
    _DICT_INITIALIZED = True


def tokenize_for_bm25(text: str) -> str:
    """Return whitespace-separated normalized tokens suitable for pg_search whitespace tokenizer."""
    if not text:
        return ""
    _ensure_dictionary()
    tokens: list[str] = []
    for raw in jieba.cut_for_search(text.lower()):
        for word in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", raw):
            if word and word not in STOPWORDS:
                tokens.append(word)
    return " ".join(tokens)
