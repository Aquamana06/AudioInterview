# Gemma 4 26B-A4B のローカル検証

既定の Qwen 設定と Cloudflare Tunnel の転送先を保持したまま、Gemma と Whisper small を検証します。
バックエンドは `127.0.0.1:8111`、フロントエンドは `127.0.0.1:5174` を使用します。
検証データは `backend/instance/gemma-local/` に保存します。

## 起動

Gemma の公式重みを `backend/instance/models/gemma-4-26B-A4B-it/` に取得した後、
次のコマンドを別々のターミナルで実行します。
32GB GPU では Qwen と Gemma の同時常駐を避け、既存の GPU プロセスを確認してください。

バックエンド:

```bash
cd /home/mana/AudioInterview/backend
uv run main.py --profile gemma-local
```

フロントエンド:

```bash
cd /home/mana/AudioInterview/frontend
npm run dev:gemma
```

画面は <http://127.0.0.1:5174>、モデルの準備状態は
<http://127.0.0.1:5174/health> または <http://127.0.0.1:8111/health> で確認できます。
API が受付を始めるのは Gemma と Whisper のウォームアップ完了後です。
検証用 DB の初期管理者は `admin` / `admin` です。
停止は各ターミナルで `Ctrl+C` を押します。通常の `uv run main.py` と
`npm run dev` はこれまでどおり Qwen の構成を使用します。

VS Code Remote SSH から利用する場合は、VS Code の「ポート」で Linux 側の `5174` を
クライアント PC に転送してください。ブラウザでの音声録音には localhost または HTTPS が必要です。

## 比較と公開切り替え

同じ面談入力で応答時間、日本語の質問、プロフィールや要約の JSON 出力、
Whisper の文字起こしを確認します。短い入力だけでなく、長い履歴でも GPU メモリを測定します。

```bash
nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free --format=csv
```

Gemma は既定の `llm/config.yaml` と同じ NF4 4bit、入力上限 8192 トークン、
thinking 無効で検証します。A4B は推論時のアクティブパラメータ数であり、
モデル全体の保存容量や GPU 使用量が 4B 相当になることを意味しません。

Transformers 5.22.2 / bitsandbytes 0.50.2 で確認しています。
Gemma の MoE の重みを各 expert の Linear に展開してから量子化し、
通常の Linear のみを圧縮したときに MoE の重みが BF16 のまま残る問題を避けています。

2026-12-03 の RTX 5090 32GB での確認では、Gemma と Whisper small の
ウォームアップ後が 18,743 MiB、7,961 トークンの入力処理後が 18,823 MiB でした。
これは各処理後の GPU 全体の値であり、すべての入力・出力条件での最大値ではありません。
日本語の面談応答、JSON 抽出、実音声の文字起こしを確認しています。
実測の詳細は `backend/instance/gemma-local/performance.json` に保存しています。

追加した起動設定・expert 変換のテストとフロントエンドのビルドは通過しています。
バックエンド全体は 179 テストを実行し、既存の面談方針文言
（「相手の質問に短く答え」と「相手の質問に対して短く答え」）の期待値不一致で
5 件の失敗が残っています。この文言は今回変更していません。

この手順は既存の Cloudflare Tunnel や 8000 番ポートの設定を変更しません。
公開切り替えは検証結果を確認した後の別作業です。
