# FastAPI製LLM APIへの切り替えガイド

このドキュメントは、本プロジェクトのプログラムを **Swagger UI（FastAPI製）のローカルLLM API** で動かすために必要な変更点をまとめたものです。

---

## 1. 現状のLLM接続箇所（変更対象）

LLM呼び出しはすべて `pdf_translator.py` の `Translator` クラスに集中しています。具体的には次の3箇所が変更対象です。

| ファイル | クラス／関数 | 役割 |
|---|---|---|
| `pdf_translator.py` | `Translator.__init__` | LLMクライアントの初期化 |
| `pdf_translator.py` | `Translator.translate_batch` | 翻訳リクエストの送信 |
| `pdf_translator.py` | `Translator._parse_response` | LLM応答からのJSON抽出 |

加えて、検証用のサブエージェント呼び出し（`extract_test_data.py` 経由のテストフロー）は **FastAPIに切り替えると不要** になり、すべて `Translator` 経由でテストできます。

---

## 2. FastAPI側の前提（推奨エンドポイント仕様）

ローカルLLMをFastAPIでラップする場合、本プログラムが期待する**最小限のエンドポイント**は以下の通りです。

### エンドポイント: `POST /v1/translate`

#### リクエスト（JSON）

```json
{
  "source_lang": "ja",
  "target_lang": "en",
  "items": [
    {"id": 0, "text": "機械学習の概要", "max_chars": 30},
    {"id": 1, "text": "AIエージェントとは", "max_chars": 25}
  ],
  "retry_hint": null
}
```

| フィールド | 型 | 説明 |
|---|---|---|
| `source_lang` | string | ISO 639-1 形式（"ja", "en", "zh"等） |
| `target_lang` | string | 同上 |
| `items` | array | 翻訳対象のスパン配列 |
| `items[].id` | int | 一意なID（応答とのマッピング用） |
| `items[].text` | string | 原文 |
| `items[].max_chars` | int | 訳文の最大文字数（守るべき制約） |
| `retry_hint` | string | 任意。再翻訳時のヒント（"前回より短く"等） |

#### レスポンス（JSON）

```json
{
  "translations": [
    {"id": 0, "translation": "Overview of Machine Learning"},
    {"id": 1, "translation": "What is an AI agent"}
  ]
}
```

> **重要**：レスポンスは `translations` 配列を含むこと。各要素は必ず `id` と `translation` を持つ。順序は問わない（IDで紐付け）。

### Swagger UI で確認できる必須情報

FastAPI起動時に `http://localhost:8000/docs` で開く Swagger UI で、以下を確認できる構成にしておくと連携が楽になります。

- エンドポイントの完全URL
- 認証方式（必要なら `Authorization: Bearer <token>` などのヘッダ）
- リクエスト・レスポンスのスキーマ

---

## 3. 変更が必要な3つのコードブロック

`pdf_translator.py` を以下のように書き換えます（既存コードと差し替えるパッチとして示します）。

### 3.1 `TranslationConfig` に接続情報を追加

```python
# pdf_translator.py の TranslationConfig dataclass に追加
@dataclass
class TranslationConfig:
    # ... 既存フィールド ...

    # ▼ FastAPI 接続用フィールドを追加
    api_endpoint: str = "http://localhost:8000/v1/translate"
    api_key: Optional[str] = None      # Bearer トークン（不要なら None）
    api_timeout: float = 60.0          # 秒
    api_provider: str = "fastapi"      # "anthropic" / "fastapi" を切り替え可能に
```

### 3.2 `Translator.__init__` を書き換え

```python
import os
import httpx  # pip install httpx --break-system-packages

class Translator:
    def __init__(self, config: TranslationConfig):
        self.config = config
        self.client = None

        if config.dry_run:
            return

        if config.api_provider == "fastapi":
            # FastAPI 用の HTTP クライアント
            headers = {"Content-Type": "application/json"}
            if config.api_key:
                headers["Authorization"] = f"Bearer {config.api_key}"
            self.client = httpx.Client(
                base_url=config.api_endpoint.rsplit("/", 1)[0],
                headers=headers,
                timeout=config.api_timeout,
            )
            self._endpoint_path = config.api_endpoint.rsplit("/", 1)[1]

        elif config.api_provider == "anthropic":
            # 従来の Claude API（互換性のために残す）
            if not _HAS_ANTHROPIC:
                raise RuntimeError("anthropic ライブラリ未インストール")
            self.client = anthropic.Anthropic()

        else:
            raise ValueError(f"未対応の api_provider: {config.api_provider}")
```

### 3.3 `Translator.translate_batch` を書き換え

```python
def translate_batch(
    self,
    spans: list[TextSpan],
    max_chars_per_span: list[int],
    retry_hint: Optional[str] = None,
) -> list[str]:
    if self.config.dry_run:
        return [self._mock_translate(s.text) for s in spans]

    if self.config.api_provider == "fastapi":
        return self._call_fastapi(spans, max_chars_per_span, retry_hint)
    elif self.config.api_provider == "anthropic":
        return self._call_anthropic(spans, max_chars_per_span, retry_hint)
    else:
        raise ValueError(f"未対応の api_provider: {self.config.api_provider}")


def _call_fastapi(
    self,
    spans: list[TextSpan],
    max_chars_per_span: list[int],
    retry_hint: Optional[str],
) -> list[str]:
    payload = {
        "source_lang": self.config.src_lang,
        "target_lang": self.config.tgt_lang,
        "items": [
            {"id": s.span_id, "text": s.text, "max_chars": m}
            for s, m in zip(spans, max_chars_per_span)
        ],
        "retry_hint": retry_hint,
    }
    response = self.client.post(f"/{self._endpoint_path}", json=payload)
    response.raise_for_status()
    data = response.json()
    # id 順に揃えて返す
    by_id = {t["id"]: t["translation"] for t in data["translations"]}
    return [by_id.get(s.span_id, "") for s in spans]


# 既存の Anthropic コードを別メソッドに切り出すだけ
def _call_anthropic(self, spans, max_chars_per_span, retry_hint):
    # （現状の translate_batch の中身をここに移動）
    ...
```

### 3.4 CLI に `--api` オプションを追加

```python
# parse_args 内
p.add_argument("--api", default="fastapi",
               choices=["fastapi", "anthropic"],
               help="使用するLLM API (既定: fastapi)")
p.add_argument("--api-endpoint", default="http://localhost:8000/v1/translate",
               help="FastAPI のエンドポイントURL")
p.add_argument("--api-key", default=None,
               help="Bearer トークン (必要なら)")

# main 内、config_kwargs に追加
config_kwargs.update(dict(
    api_provider=args.api,
    api_endpoint=args.api_endpoint,
    api_key=args.api_key or os.environ.get("LLM_API_KEY"),
))
```

---

## 4. FastAPI サーバ側の最小実装例

ローカルLLM（例: Ollama, vLLM, llama.cpp, LM Studio 等）をラップするFastAPIサーバの最小例です。

```python
# llm_api_server.py
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional
import httpx  # またはLLMライブラリ

app = FastAPI(title="Local LLM Translation API", version="1.0")


class TranslateItem(BaseModel):
    id: int
    text: str
    max_chars: int


class TranslateRequest(BaseModel):
    source_lang: str
    target_lang: str
    items: list[TranslateItem]
    retry_hint: Optional[str] = None


class TranslateResult(BaseModel):
    id: int
    translation: str


class TranslateResponse(BaseModel):
    translations: list[TranslateResult]


@app.post("/v1/translate", response_model=TranslateResponse)
def translate(req: TranslateRequest):
    """バッチ翻訳エンドポイント。

    内部で任意のローカルLLMにプロンプトを投げて翻訳結果を返す。
    """
    # プロンプト構築
    src = LANG_NAMES.get(req.source_lang, req.source_lang)
    tgt = LANG_NAMES.get(req.target_lang, req.target_lang)
    items_json = [
        {"id": it.id, "text": it.text, "max_chars": it.max_chars}
        for it in req.items
    ]
    prompt = build_prompt(src, tgt, items_json, req.retry_hint)

    # ▼ ここでローカルLLMを呼ぶ（Ollama例）
    llm_response = call_local_llm(prompt)

    # 応答パース
    try:
        translations = parse_llm_json(llm_response)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"LLM応答のパース失敗: {e}")

    return TranslateResponse(translations=[
        TranslateResult(id=t["id"], translation=t["translation"])
        for t in translations
    ])


LANG_NAMES = {
    "ja": "日本語", "en": "English", "zh": "中国語",
    "ko": "韓国語", "de": "ドイツ語", "fr": "フランス語",
}


def build_prompt(src, tgt, items, retry_hint):
    import json
    lines = [
        f"以下のテキストを{src}から{tgt}に翻訳してください。",
        "各項目には最大文字数(max_chars)が指定されています。これを超えないこと。",
        "出力は厳密にJSON配列で、各要素は id と translation を持つこと。",
    ]
    if retry_hint:
        lines.append(f"再翻訳ヒント: {retry_hint}")
    lines.append("")
    lines.append("入力:")
    lines.append(json.dumps(items, ensure_ascii=False, indent=2))
    return "\n".join(lines)


def call_local_llm(prompt: str) -> str:
    """ローカルLLMに問い合わせる。Ollamaの例。"""
    response = httpx.post(
        "http://localhost:11434/api/generate",
        json={
            "model": "llama3.1:8b",  # またはお使いのモデル名
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.3},
        },
        timeout=120.0,
    )
    response.raise_for_status()
    return response.json()["response"]


def parse_llm_json(text: str) -> list[dict]:
    """LLM応答からJSON配列を抽出。"""
    import re, json
    match = re.search(r"\[\s*\{.*?\}\s*\]", text, re.DOTALL)
    if not match:
        raise ValueError(f"JSON抽出失敗: {text[:200]}")
    return json.loads(match.group(0))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
```

### 起動方法

```bash
pip install fastapi uvicorn httpx pydantic
python llm_api_server.py
# → http://localhost:8000/docs で Swagger UI が開く
```

---

## 5. 切り替え後の利用例

### 5.1 ローカルLLM経由でPDF翻訳

```powershell
# FastAPI サーバを別ターミナルで起動
python llm_api_server.py

# 別ターミナルで翻訳実行
python pdf_translator.py "pdf\案内用_2026_総合科学特論（web3・AI概論）授業計画.pdf" `
    --profile table --src ja --tgt en `
    --api fastapi `
    --api-endpoint http://localhost:8000/v1/translate `
    -o out_table.pdf --log table.log.json
```

### 5.2 認証付きエンドポイント

```powershell
$env:LLM_API_KEY = "your-bearer-token"
python pdf_translator.py "pdf\input.pdf" --api fastapi `
    --api-endpoint https://your-llm-server.example.com/v1/translate
```

### 5.3 既存のClaude APIに戻したい場合

```powershell
$env:ANTHROPIC_API_KEY = "sk-ant-..."
python pdf_translator.py "pdf\input.pdf" --api anthropic
```

---

## 6. 検証スクリプトの修正

`extract_test_data.py` / `fit_real_translations.py` などのテストスクリプトは、Agent ツール経由で翻訳していました。FastAPI に切り替える場合は、これらを「`Translator` クラスを使ったテスト」に書き換えるか、廃止して `pdf_translator.py` 本体だけで完結させるのが推奨です。

具体例:

```python
# 旧: Agent ツールに翻訳依頼
#   → サブエージェントが Read/Write でファイルを介してやりとり

# 新: Translator クラスを直接使用
from pdf_translator import TranslationConfig, Translator, TextSpan

config = TranslationConfig.for_profile(
    "table", src_lang="ja", tgt_lang="en",
    api_provider="fastapi",
    api_endpoint="http://localhost:8000/v1/translate",
)
translator = Translator(config)
spans = [...]  # TextSpan のリスト
result = translator.translate_batch(spans, [30, 30, ...])
```

---

## 7. 想定される注意点

| 項目 | 注意点 |
|---|---|
| **LLMのJSON応答精度** | ローカルLLM（特に小型モデル）は厳密なJSON出力が苦手なことがあります。FastAPIサーバ側で複数回パースを試みる／JSONモードを使う等の対策が必要 |
| **長さ制約の遵守** | 小型モデルでは `max_chars` を守らないことが多いです。`Translator` 側に「制限超過なら再翻訳」のループは既にありますが、サーバ側でも事前に文字数チェックして強制トリムする実装を入れると安定します |
| **バッチサイズ** | ローカルLLMはコンテキスト長が短いことが多いです。`config.batch_size` を 5〜10 程度に下げてください |
| **タイムアウト** | ローカルLLMは遅いので `api_timeout` を 120〜300秒に伸ばしておくこと |
| **並列度** | サーバ側がシングルスレッドなら、クライアント側でバッチを順次送る必要があります（現在の実装でOK） |
| **温度設定** | 翻訳の安定性のため、サーバ側で `temperature=0.1〜0.3` を推奨 |

---

## 8. 移行チェックリスト

切り替え作業の手順を以下にチェックリスト化しました。

- [ ] **8.1** FastAPI サーバの `/v1/translate` を実装し、Swagger UI で動作確認
- [ ] **8.2** `pip install httpx --break-system-packages` を実行
- [ ] **8.3** `pdf_translator.py` の `TranslationConfig` に接続情報フィールドを追加（§3.1）
- [ ] **8.4** `Translator.__init__` を二分岐に書き換え（§3.2）
- [ ] **8.5** `Translator.translate_batch` を `_call_fastapi` / `_call_anthropic` に分割（§3.3）
- [ ] **8.6** CLI に `--api` / `--api-endpoint` / `--api-key` を追加（§3.4）
- [ ] **8.7** `--api fastapi --dry-run` で実行し、レイアウト処理だけ確認
- [ ] **8.8** FastAPI サーバを起動して `--api fastapi` で本番実行
- [ ] **8.9** 出力PDFとログJSONを確認、`overflow_warning` が許容範囲内であることをチェック
- [ ] **8.10** 必要に応じて `batch_size`、`api_timeout`、`retranslate_attempts` を調整

---

## 9. 参考: なぜFastAPI抽象化を入れる価値があるか

| 観点 | 効果 |
|---|---|
| **モデル選択の自由度** | Ollama, vLLM, LM Studio, 自前のFine-tuned model など、FastAPIでラップできるものなら何でも切り替え可能 |
| **コスト** | 大量PDFを翻訳する場合、ローカルLLMで処理すればAPIコストがゼロ |
| **オフライン動作** | 機密文書をクラウドに出さずに翻訳できる |
| **応答スキーマの統一** | 本ツールが期待する `{translations: [...]}` 形式に揃えれば、内部で使うLLMはどれでもよい |
| **A/Bテスト** | 同じ入力をローカル/クラウドの両方に送って品質比較が容易 |

---

このガイドの変更を適用すれば、本プログラムは特定のLLMベンダーに依存せず、Swagger UI付きの任意のFastAPIサーバ経由で動作します。
