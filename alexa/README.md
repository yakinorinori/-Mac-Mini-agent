# Alexa連携の設定（Phase 7）

「アレクサ、マイアシスタントで画面のスクショを撮ってをお願い」のように話しかけると、
Mac miniの本番Botが依頼を処理し、結果をTelegramへ送ります。Alexaは「受け付けました」とだけ答えます。

経路: Echo → Alexa-hostedスキル（無料） → Tailscale Funnel → Mac miniの窓口（`ops/alexa_gateway.py`）→ 本番Bot

## Mac mini

1. Tailscaleを入れてログインする（App Store版、またはスタンドアロン版。Funnelに必要）
2. 共有の秘密を作る（表示された値を控える。チャットやGitHubには貼らない）
   ```bash
   cd ~/TelegramBot && git pull && .venv/bin/python -m ops.alexa_gateway --new-secret
   ```
3. 窓口を登録する（127.0.0.1:8787 で待ち受ける）
   ```bash
   .venv/bin/python -m ops.install --only alexa
   ```
4. Funnelで公開する（窓口だけを公開する。ほかのポートは公開しない）
   ```bash
   tailscale funnel --bg 8787
   tailscale funnel status   # https://<名前>.ts.net を控える
   ```
5. 本番Botへ反映する（Ops Botで `/deploy`）

## Alexa開発者コンソール（developer.amazon.com/alexa/console/ask）

1. スキルの作成 → 名前「マイアシスタント」、言語「日本語」、モデル「カスタム」、ホスティング「Alexa-hosted (Python)」
2. ビルド → 対話モデル → JSONエディタに `interaction_model_ja-JP.json` を貼って保存し、モデルをビルド
3. コードエディタ → `lambda/lambda_function.py` をこのフォルダの `lambda_function.py` で置き換え、
   `SHARED_SECRET`（手順2の値）、`GATEWAY_URL`（`https://<名前>.ts.net/alexa`）、
   `SKILL_ID`（ビルド画面のスキルID）を書き換えてデプロイ
4. テスト → 「開発中」にして、シミュレーターで「マイアシスタントを開いて」→「画面のスクショを撮ってをお願い」
5. 同じAmazonアカウントのEchoでも、開発中のスキルとしてそのまま使える（公開の審査は不要）

## 注意
- Alexa経由の依頼も、メール送信などは今までどおりTelegramの承認ボタンで確認する
- 開発モードの「送信」「終了」は、Alexaからは受け付けない（聞き間違い対策）
- 5分以上前の依頼（Botが止まっていた間のもの）は実行しない
- 窓口を止める: `tailscale funnel --bg 8787 off`、または `launchctl bootout gui/$(id -u)/com.agent.alexa`
