# CLAUDE.md — shasou-core
このファイルはClaude Code が shasou-core を実装・拡張する際の指針。設計判断の背景と「なぜそうなっているか」を集約する。**コードを書く前に必ず読むこと。**

## 0. shasou-core とは
shasou (車窓, *shasō*) エコシステムの共有スキーマ・規約パッケージ。実車/CARLAで収集したEnd-to-end自動運転向けデータを、OpenLABEL の概念に基づくレコードとして保持・キュレーションし、nuScenes 形式等へ出力する一連のツール群が、この1パッケージの契約を共有する。まずはshasouエコシステムの概要について解説する
### shasou eco system概要
shasouエコシステムは、以下のフローでEnd-to-end自動運転向けのデータ収集・キュレーションを実施

```mermaid
flowchart LR
    A["車載収録<br/><span style='font-size:16px'>ROS 2 / MCAP</span>"]
    B["生データ保管<br/><span style='font-size:16px'>bag・校正・タグ</span>"]
    C["OpenLABELレコード変換<br/><span style='font-size:16px'>Raw層への取り込み</span>"]
    D["Scene切り取り<br/><span style='font-size:16px'>Scene境界作成</span>"]
    E["nuScenes形式出力<br/><span style='font-size:16px'>nuScenes JSON出力</span>"]
    A --> B --> C --> D --> E
```

shasouエコシステムは、以下4リポジトリから構成される
- **shasou-recorder**: Jetson等で動作させ、車載収録を実施するツールキット (ROS 2 / MCAP)。想定している概要は`docs/recorder_summary.md`も参照
- **shasou-studio**: recorderで取得したデータをインポートして保管し、OpenLABEL の概念に基づくレコードへの変換 (Raw層取り込み)、Scene切り取り、nuScenes形式出力等を実施するためのWebアプリ。データキュレーションのための分析機能も含む。**内部の保持形式は OpenLABEL の概念 (objects / actions / events / contexts / frames / streams / coordinate_systems) でモデル化した DB で、nuScenes は出力形式の 1 つ**にすぎない (§7)
- **shasou-core** (本リポジトリ): 上記 2 つが共有するmanifestスキーマ・MCAPトピック規約・trajectory成果物形式をPydantic + JSON Schemaで定義
- **shasou-msgs**: shasou-recorderとのやり取りに使用するROSメッセージ

#### データの階層構造
記録されるデータは以下の階層構造を持つ

```mermaid
erDiagram
    vehicle_type ||--o{ platform : ""
    platform ||--o{ vehicle : ""
    vehicle ||--o{ calibration : ""
    vehicle ||--o{ drive : ""
    calibration ||--o{ drive : ""
    
    vehicle_type {
        string vehicle_type_id
        string can_defaults
    }
    platform {
        string platform_id
        string vehicle_type_id
        string sensor_rig
    }
    vehicle {
        string vehicle_id
        string platform_id
        string can_overrides
    }
    calibration {
        string calib_id
        string vehicle_id
        date captured_at
    }
    drive {
        string drive_id
        string vehicle_id
        string calib_id
        string status
        string archive_status
    }
```

- vehicle_type: 車種を表す。ホイールベース・外形寸法等の公称物理パラメータと、CAN仕様のデフォルト（can_defaults）を持つ。同一vehicle_typeでも個体差でCAN仕様が異なりうる分はvehicleのcan_overridesが上書きする。shasou-studioで定義を作成・管理し、recorderは同期時にvehicleから紐付けて取得（studio非依存のローカル定義でも動作可）
- platform: センサ構成（sensor_rig）・車種（vehicle_type）が一致するデータをグルーピングしたもの。同一platformに複数の車両個体（vehicle）が属しうる（フリート運用）。shasou-studioで定義を作成・管理し。recorderは同期時にvehicleから紐付けて取得（studio非依存のローカル定義でも動作可）。学習データセットの構成 (複数 platform を混ぜるか) は studio の責務で、 platform は収録リグの同一性という客観的事実だけを表す
- vehicle: 車両個体を表す。所属platform（platform_id）と、車種デフォルト仕様を個体ごとに上書きするCAN仕様（can_overrides）を持つ。実効CAN仕様は車種のcan_defaultsをcan_overridesが覆って求める。運用管理情報はshasou-studioの責務でcoreは持たない。shasou-studioで登録・管理し、recorder同期時のキーとして作用する（studio非依存のローカル定義でも動作可）
- calibration: キャリブレーション1回ごとに作成される（複数センサを含む）。**キャリブ値は個体固有**なので vehicle 配下に置く。他車両へ流用してはならない。**計算・管理は studio の責務**で、recorder は定義として同期して読むだけ。ただしキャリブ用データの収録 (チェッカーボード撮影等) は通常の収録なので`record --now` を使い、`tags` に用途を残せばよい (専用機能は持たない)
- drive: 1走行ごとに取得され、IDとしてdrive_idが割り当てられる。1つのdriveがnuScenes形式変換後のlogと1対1で対応。shasou-recorderが走行ごとに自動作成する

#### データ収集のワークフロー
データ収集は以下の流れで実施
1. 設定のrecorderへの共有 ：shasou-studioで作成したplatform定義等の設定を、shasou-recorder側にダウンロード
2. 車上Jetson＋SSD（NVMe）で収録 ：shasou-recorderが実施
3. NAS：shasou-studioの直近数ヶ月程度のデータのストレージとして使用。書き込みはshasou-recorderが実施
4. S3：shasou-studioのアーカイブデータのストレージとして使用

各レコード（データの階層構造におけるdrive）はワークフローのどこにあるかをメタデータの`status`および`archive_status`で保持する。
- `status`は以下の状態から選ぶ
    - `recorded`：収録完了（車上SSDに存在）
    - `transferred`：NASへコピー完了（まだ検証前）
    - `verified`：チェックサム照合が通った（NAS上で健全性確認済み）
    - `imported`：shasou-studioがRaw層に取り込んだ
- `archive_status`は以下の状態から選ぶ
    - `none`：NASのみ
    - `archived`：S3標準
    - `glacier`：Glacier Deep Archive退避

## Directory Structure
shasou-coreは以下のディレクトリ構造を持つ。各ファイルの詳細は「3. ファイル別ガイド」で後述

```
shasou-core/
├── pyproject.toml              # 依存: pydantic v2のみ。extras: [io] pyarrow
├── README.md                   # スキーマ定義リポジトリに一般的に必要な内容を記述
├── CONTRIBUTING.md             # 「フレームワーク依存禁止」の規律を明文化
├── src/shasou_core/
│   ├── __init__.py
│   ├── version.py
│   ├── constants.py
│   ├── frames.py
│   ├── schemas/
│   │   ├── common.py
│   │   ├── platform.py
│   │   ├── vehicle.py
│   │   ├── manifest.py
│   │   ├── calibration.py
│   │   ├── topics.py
│   │   ├── events.py
│   │   ├── health.py
│   │   └── trajectory.py
│   ├── validation.py
│   └── io/                     # extra [io]
│       └── trajectory_io.py
├── jsonschema/v1/
├── scripts/
│   ├── export_jsonschema.py
│   └── check_dependencies.py   # 依存規律の番人 (§1.1)
└── tests/
    ├── test_*.py               # スキーマ単体 + 往復一致テスト
    └── fixtures/               # ★CARLAブリッジが実際に出力したmanifest等を実例フィクスチャとして格納
```

## 1. 絶対に守る規律

### 1.1 依存の規律 (最重要)
**ランタイム依存は pydantic のみ。** FastAPI / SQLAlchemy / ROS / numpy 等への
依存を `dependencies` に追加してはならない。理由: recorder は Jetson 上で動き、
Web アプリ都合の依存が混入すると車載側のビルドが汚れる。
- I/O 系 (pyarrow 等) は `[io]` のような optional extra に隔離する
- ROS 型はすべて**文字列**で表現する (`"sensor_msgs/msg/Image"`)。ROS への実依存は
  recorder の責務

### 1.2 スキーマ変更は SCHEMA_VERSION を伴う
`version.py` の `SCHEMA_VERSION` はデータ契約の SemVer。constants.py / schemas 各種
(manifest / platform / vehicle / calibration / trajectory 等) / topics 規約を
変えたら上げる。manifest は書き込み時の版を記録し、読み手は MAJOR 一致を要求する
(`DriveManifest.is_schema_compatible`)。

### 1.3 生成物はコミットするが手で書かない
JSON Schema (`jsonschema/v1/`) は `model_json_schema()` からの生成物。CI で
「生成し直して差分ゼロ」を検証する。手編集しない。

---

## 2. 揺るがない設計思想 (エコシステム全体の憲法)

これらは過去の長い議論で確定した原則。実装判断で迷ったらここに立ち返る。

### 2.1 「正はソースに近い側」/ 非破壊・再生成可能
一次データ (MCAP) は不変。派生物 (nuScenes 出力、trajectory、events.jsonl) は
いつでも再生成できる。生値を焼き込まず、加工は下流の責務にする。
- 例: RADAR は生の相対動径速度のみ記録。自車運動補償 (vx_comp 相当) はエクスポータ
- 例: events.jsonl は bag からの派生物。正は bag 側
- 例: LiDAR は無補正のセンサフレームで記録。deskew は下流

### 2.2 token は切り出し前に確定し、以降不変
sample 等の token は Raw 層で採番し、Scene 切り出しが変わっても変えない。これに
より sample_annotation / instance 資産が切り出し変更に耐える。導出 token は
`derived_token()` (uuid5) で決定的に生成し、再エクスポートで安定させる。

### 2.3 内部表現は正規化、出力表現は互換優先
内部 (studio の OpenLABEL 概念ベースの DB) は正規化して持ち、nuScenes 出力時に
互換のため複製・並び替えする。
- ego_pose は内部で正規化 (同時トリガならスイープ 1 ポーズ)、出力で sample_data
  ごとに複製 (nuScenes は ego_pose:sample_data = 1:1 を仮定)
- quaternion は内部 ROS 順 (xyzw)、nuScenes 出力で (wxyz) へ並び替え
- size は内部でフルサイズ+軸明示、nuScenes 出力で w,l,h 順へ

### 2.4 右手系のみ
shasou の世界に左手系 (CARLA/Unreal) は存在しない。CARLA ブリッジの境界で一度だけ
右手系へ変換し、以降は右手系。位置 `(x,-y,z)`、RPY `(roll,-pitch,-yaw)`、
舵角は左転舵正。変換は 1 モジュールに集約し散在させない。

### 2.5 チャネル集合の正は platform 定義
core は台数構成を固定しない。core が持つのは**命名規約** (`CAM_`/`LIDAR_`/`RADAR_`
プレフィックス + 大文字英数字)。実際のチャネル集合は platform.sensor_rig が正。
`NUSCENES_*_CHANNELS` は参考デフォルトであって上限ではない (6 台に限定しない)。

### 2.6 座標フレーム規約
- `base_link` = 後軸中心を路面高さへ投影した点 (nuScenes ego と同一)。空車時の
  静的高さで車体に剛結 (サス追従しない)
- センサフレーム = チャネル名小文字。カメラは `_optical` を追加 (Z前/X右/Y下)
- 画像トピックの frame_id は光学フレーム
- 動的 tf (map→base_link) は bag に記録しない。ego pose はトピック/trajectory で表現
- OpenLABEL の座標系との対応は §7.2 (`base_link` = `vehicle-iso8855`。nuScenes の
  global は `odom` ではなく `map`)

### 2.7 時刻同期は「行わず、記録し、測る」
gPTP による時刻同期やハードウェアトリガによる撮像タイミング同期は、**センサ・
ドライバ・OS (ptp4l / phc2sys 等) の責務**であり、core / recorder は同期処理も
時刻補正も行わない。core / recorder の責務は次の 2 つだけ:

1. **どう同期していたかを記録する** — 同期方式・stamp の意味・トリガグループは
   リグ設計で決まる静的な事実なので platform 定義 (`ChannelSpec`) に宣言する (§4.11)
2. **実際に同期できていたかを測る** — 受信遅延・トリガグループ内のずれを
   health に計測値として残す (良否判定は持たない: §4.4)

時刻の意味づけ:
- `header.stamp` = **センサが取得した時刻** (カメラは露光、LiDAR はスキャン)。
  どの瞬間 (開始/中央/終了) かは `ChannelSpec.stamp_reference` が宣言する。
  stamp を書き換えたり補正したりしない (§2.1)
- bag の記録時刻 (MCAP の log_time) = **recorder の受信時刻** (ノードの時計)。
  両方が bag に残るので、受信遅延 (log_time − header.stamp) はいつでも再計算できる
- 実車では recorder ホスト (Jetson) のシステム時計も PTP の時刻系に入っている
  必要がある (受信時刻と stamp が同じ時刻系で比較できるため)。CARLA では両方とも
  sim 時刻 (`/clock`, use_sim_time)

この方針により、同期品質の判断 (例: nuScenes 出力時に「何 ms 以内なら同じ sample
とみなすか」の許容幅) は、宣言 (platform) と実測 (health / bag) を材料に studio が
行える。

---

## 3. ファイル別ガイド

### 実装済み (人間レビュー済み、勝手に変えない)
| ファイル | 役割 | 注意 |
|---|---|---|
| `version.py` | SCHEMA_VERSION と互換判定 | |
| `constants.py` | 単位規約・チャネル命名規約・時刻換算 | 「憲法」。変更は要 SCHEMA_VERSION |
| `frames.py` | tf tree・フレーム命名・静的 tf 期待値 | チャネル集合は引数で受ける (固定リスト持たない) |
| `schemas/common.py` | Token/時刻/Vector3/Quaternion/enum 群 | `EgoPoseBackend` はここが定義元 (共有語彙) |
| `schemas/topics.py` | MCAP トピック契約をデータとして定義 (型・QoS・記録対象) | RADAR=velocity_radial のみ必須。Depth は gt 配下。QoS は文字列 enum (ROS 非依存)。`recorded=False` = publish されるが録らない |
| `schemas/manifest.py` | DriveManifest | チャネルは命名規約のみ検証 (実在検証は validation)。`tags` は source 固有の分類軸を吸収する自由 KV (§4.9) |
| `schemas/trajectory.py` | 軌跡成果物スキーマ | 選択肢 B: 1 drive 1 対多 backend |
| `schemas/platform.py` | Platform/ChannelSpec/CameraConfig/TimeSyncMethod/StampReference | 構成の**宣言** (公称値・型参照・期待レート `expected_hz`・時刻同期 §4.11)。実測値は calibration 側。車両パラメータは vehicle.py。`trigger_groups()` が基準チャネル規則を 1 か所に集約 |
| `schemas/vehicle.py` | VehicleType/Vehicle/CanSpec/VehicleDimensions | 車種の公称値+CAN デフォルトと個体の CAN 上書き。`effective_can_spec` で実効仕様を合成 (フリート運用) |
| `schemas/calibration.py` | CalibrationSet/SensorCalibEntry/CameraIntrinsics/SensorExtrinsics | キャリブ 1 回ごとの**実測値** (車両個体固有。`vehicle` 必須)。token は derived_token で決定的生成 |
| `schemas/events.py` | EventTag (events.jsonl 1 行 = ROS EventTag ペイロード) | type=閉じた enum / source=str (規約強制) / label=自由。timestamp のみ strict |
| `schemas/health.py` | TopicStat/TopicStats/DiskStats/TimingStats/Histogram/TriggerGroupSkew (topic_stats.json) | 計測値の器。良否判定は持たない (閾値は呼び出し側)。受信遅延・トリガずれの計測は §4.11。ヒストグラムは自己記述 edges |
| `io/trajectory_io.py` | Parquet 読み書き (extra) | pyarrow 依存はここだけ |
| `validation.py` | 横断検証 (manifest×platform×calib×topics×時刻同期) | Issue リストを返す (例外投げない)。`validate_time_sync` は宣言と source の矛盾を拾う (§4.11) |
| `scripts/export_jsonschema.py` | 全スキーマの JSON Schema 生成 / `--check` | 出力は決定的 (sort_keys)。生成物は手編集禁止 |
| `scripts/check_dependencies.py` | 依存規律の番人 (§1.1) | io を除く全モジュールを pyarrow 抜きで import |
| `jsonschema/v1/*.json` | 上記の生成物 (コミット対象) | 手で書かない。CI が差分ゼロを検証 |
| `.github/workflows/ci.yml` | pytest + JSON Schema 差分ゼロ + 依存規律 | Python 3.10 / 3.13 マトリクス |

### 残タスク
| 箇所 | やること |
|---|---|
| `validation.py` の `TODO(next)` | `ChannelSpec.nominal_mount` (設計搭載位置) と `SensorExtrinsics` (実測) の乖離検証。許容閾値 (並進 [m] / 回転 [rad]) の設計が必要 |
| OpenLABEL プロファイル (要設計) | studio の内部表現と出力で共有する shasou の OpenLABEL 規約 (§7.5)。置き場所 (frames.py に座標系名を足すか、新モジュールか) から設計する |
| 同期状態トピック (後回し) | PTP のロック状態・マスターとの時刻差を時系列で残す `sync/status` 契約。別ノードが publish し recorder は録るだけ (recorder が ptp4l 等を直接叩かない)。必要になってから topics.py に追加 |

時刻同期の宣言 (platform.py) / 計測の器 (health.py) / 横断検証 (validation.py) は
0.6.0 で実装済み。確定した設計判断は §4.11 を参照。

---

## 4. 実装済みタスクで確定した設計判断

§4 の CLI 実装タスクは全て完了済み。以降の変更で前提を崩さないよう、そのとき
確定した判断を記録する (背景の議論は各ファイルの docstring にもある)。

### 4.1 platform.py / 4.2 calibration.py: 宣言 vs 実測の切り分け
`ChannelSpec` は**構成上の宣言** (公称解像度・FOV・期待する内部パラメータ
モデルの型参照・設計搭載位置 `nominal_mount`) を持ち、係数値は持たない。
`CalibrationSet` の entry は**キャリブ 1 回ごとの実測値** (`CameraIntrinsics`
の実測係数・`SensorExtrinsics` の実測搭載位置)。両者に現れる解像度・搭載位置は
重複ではなく公称/実測のペアで、照合は validation.py の責務。
歪みモデル語彙 `CameraIntrinsicsModel` は platform.py が定義元で calibration.py
が import して共有する (照合が enum 比較で済む)。
calibrated_sensor token は `derived_token(calib_id, channel)` で決定的生成 (§2.2)。
車両個体の物理パラメータ・CAN 仕様は platform ではなく vehicle.py が持つ (§4.8)。
Platform は車種を `vehicle_type` (VehicleType への参照 ID) で指すだけで、車両
パラメータをネストしない (車種の識別も `Platform.vehicle_type` が唯一の正)。

### 4.3 events.py: 閉じた軸と開いた軸を分ける
`type` は閉じた enum (粗い分類軸。下流が網羅的に分岐するため固定語彙。追加は
SCHEMA_VERSION 更新を伴う)、`label` は自由記述 (具体性はここが担う)、`source`
は **str 型**で既知値のみ `EventSource` に置き、命名規約 `^[a-z][a-z0-9_]*$` を
validator で強制する (OSS 利用者が core を変更せず独自デバイスを足せる)。
`timestamp` のみ `strict=True`。素の `TimestampNs` では整数値 float
(`1752641234.0`) が黙って int に強制変換され、秒を ns 欄に入れる事故が通るため。

### 4.4 health.py: 計測値の器に徹する
`TopicStats` は良否判定 (`is_healthy()` 等) を持たない。閾値は platform や運用で
変わり、core に置くと閾値変更が SCHEMA_VERSION 更新を伴うため。判定は
呼び出し側 (recorder のヘルスモニタ / studio の取り込みフィルタ) の責務。

### 4.5 export_jsonschema.py: 決定的出力
`sort_keys=True` / `indent=2` / `ensure_ascii=False` / 末尾改行 1 つ。
`model_json_schema()` の出力に手を加えない (`$id` の後付けもしない)。
出力先の `v1` は**定数**で、SemVer の MAJOR とは連動させない (0.x = 初期開発中と
契約の世代番号は別概念)。運用規則: 0.x の間は v1、MAJOR≥2 で v2 を切る。

### 4.6 validation.py: 契約との突き合わせと重大度の非対称
sensor_config に現れないトピック (gt/vehicle/clock) は、名前空間がデプロイ依存
なので**末尾セグメントの後方一致**で判定する (期待末尾は
`resolve_topic_name("", channel, contract)` から得る)。per_channel 契約は
sensor_config を contract.modality で絞って展開し、gt_depth はカメラチャネルに
展開する。重大度は「欠けるとドライブが使えないもの」を ERROR、「構成・運用で
変わりうるもの」を WARNING とし、Issue code に非対称を反映する
(`gt_topic_absent` / `gt_depth_topic_absent`、`vehicle_topic_absent` /
`vehicle_aux_topic_absent` 等)。
記録しないトピック (§5) は存在確認ループから外し (`recorded_only=True`)、無くても
Issue を出さない。一方 `allowed_keys` (想定外検知) には**含める**ので
`unexpected_topic_for_source` の誤検知にもならない。bag に入っていた場合のみ
`not_recorded_topic_present` (WARNING) を出す — データは使えるが記録設定ミスの
兆候なので、下流が選別できるよう想定外とは別 code にしている。ソース外かつ記録
しない組み合わせ (実車 bag の gt/object_attributes) は従来どおり
`unexpected_topic_for_source` (GT 混入の方が重大)。

### 4.7 テスト方針
新規スキーマごとに単体検証 + JSON/YAML 往復一致。`ShasouModel` は
`extra="forbid"` なので未知フィールド拒否もテストする。生成物は
「コードから生成し直して一致するか」をテストで固定する (§1.3)。

### 4.8 vehicle.py: 車種と車両個体の分離 (フリート運用)
同一 platform に複数の車両個体がぶら下がる運用に対応するため、車両パラメータを
platform (旧 `VehicleParams`) から切り出した。`VehicleType` (車種の公称物理
パラメータ + CAN デフォルト `can_defaults`)、`Vehicle` (個体。所属 platform と
CAN 上書き `can_overrides` のみ。運用管理情報は studio 責務)、`CanSpec` (CAN 解釈
規約。`overlay` でフィールド単位合成) を新設。実効 CAN 仕様は
`Vehicle.effective_can_spec(vehicle_type)` が「override → default → 未定義」に畳む
(Vehicle は VehicleType を直接持たず platform 経由で解決)。CAN 語彙
`SpeedSignRule`/`BrakeNormalization` は唯一の消費者が `CanSpec` になったため
vehicle.py が定義元 (platform.py から移設。循環 import 回避)。キャリブ値は個体固有の
ため `CalibrationSet.vehicle` を必須化し、validation に
`validate_vehicle_consistency` (manifest×vehicle の platform/ID 一致) と
`calibration_vehicle_mismatch` (他車両キャリブ誤用 = ERROR) を追加。破壊的変更の
ため SCHEMA_VERSION を 0.2.0 へ (0.x では MINOR が破壊的変更を担う。jsonschema は
v1 のまま)。

### 4.9 manifest.tags: 階層ではなく属性で表現する
走行の分類軸には、正式フィールドにするほど普遍的ではないが文脈ごとに必要になる
ものがある (CARLA の `route_id`、実車の `campaign` 等)。これらを正式フィールドに
すると「他の source では意味を持たないフィールド」が増えていくため、source 固有の
概念は `tags: dict[str,str]` という**属性**で吸収する。studio の検索・フィルタは
タグベースで実装する想定。キーのみ命名規約 (小文字 snake_case) を課す。
`"Route_ID"`/`"route_id"` の表記揺れが混ざるとタグ検索が効かなくなるためで、
理由も実装も events.py の `source` (`SOURCE_PATTERN`) と同じ。ただし定数は
`manifest.py` にローカルに `TAG_KEY_PATTERN` として置く (events からの import は
「タグキーがイベント source の規約に従う」という誤読を招く)。値は自由文字列。

### 4.10 topics.py: QoS と記録対象を契約に含める
契約は「型」だけでなく publisher 側の QoS と、bag への記録対象かどうか
(`TopicContract.recorded`) も持つ。詳細は §5。`recorded` を `TopicRole` の値では
なく独立フラグにしたのは、role が「どのソースに存在するか」の軸で、「録るか」は
それと直交するため (`/tf` は実車・CARLA 両方に存在して両方で録らない)。
除外リスト定数にしなかったのは、契約の属性を契約の外側に置くことになるため。

### 4.11 時刻同期: 宣言と計測の器 (§2.7 の具体化)
時刻同期は「行わず、記録し、測る」(§2.7)。その宣言 (platform) と計測 (health) を
0.6.0 で追加した (すべて Optional。0.5.0 の platform / topic_stats はそのまま読める)。
確定した判断:

- **宣言 (`ChannelSpec`)**: `time_sync` (`TimeSyncMethod`) / `stamp_reference`
  (`StampReference`) / `trigger_group` / `trigger_phase_offset_ns`。語彙 enum は
  platform.py が定義元。宣言は**構成上の事実**であって計測値ではない (§4.1 の
  宣言/実測の切り分けと同じ)。`trigger_phase_offset_ns` は `trigger_group` 指定時
  のみ許す (model_validator)。`trigger_group` の命名規約は events の `source` /
  manifest の `tags` と同じ snake_case を強制するが、定数 `TRIGGER_GROUP_PATTERN`
  は platform.py にローカルに置く (events からの import が誤読を招くため: §4.9 と同じ)。
- **`trigger_phase_offset_ns` は基準チャネルからの相対値ではなくチャネルごとの
  絶対値**とする。グループ共通のトリガ時刻から見た、このチャネルの意図した stamp
  の位相差。基準チャネルの選び方 (下記) に offset の値を依存させないため。
- **基準チャネルは `Platform.trigger_groups()` が返すリストの先頭** (= sensor_rig の
  出現順先頭)。recorder (収録中の近似 skew) と studio (bag からの正確な算出) が
  同じ基準でずれを計算できるよう、基準の決め方を core のこの 1 か所だけに置く。
  1 チャネルしかないグループも返す (良否判定は validation の責務)。
- **計測 (`TopicStat.stamp_latency` / `TopicStats.trigger_group_skews`)**: 計測値の
  器に徹する (§4.4)。recorder はオンライン累積 (O(1) メモリ) で埋めるので、分布は
  `Histogram` (固定ビン) で近似し全サンプルは保持しない。skew は recorder では
  近似 (リングバッファ対応付け)、正確な値は studio が bag から算出 (bag が正: §2.1)。
  skew の残差は `(stamp_ch − offset_ch) − (stamp_ref − offset_ref)` で符号付き、
  offset が None のチャネルは 0 とみなす。
- **`Histogram` は edges をファイル自身に持つ** (自己記述的)。既定ビン
  `DEFAULT_TIMING_BIN_EDGES_NS` を将来変えても、過去のファイルは自分の edges で
  解釈できる。`TimingStats` の min/max/mean は ns 整数、count=0 なら他は None。
- **ヒストグラムの edges と latency/skew は負値を許す**。受信遅延やずれが負になる
  のは「時計が合っていない」「ドライバが受信時刻を stamp にしている」「PTP が
  外れた」の兆候で、それを検出するための値だから捨てない (器なので判定はしない)。
- **矛盾した計測値はモデルの validator で拒否する**。良否判定 (§4.4) ではなく整合性の
  検査で、対象は: histogram がある場合の合計と count の不一致、min ≤ mean ≤ max の
  違反、count=0 なのに min/max/mean/histogram がある、グループ / チャネルの重複、
  基準チャネル自身が `channels` にある。**platform との突き合わせ** (channels が実際に
  そのグループのメンバーか等) はモデルでは行わず validation.py の責務とする。
- **`unmatched_count` はチャネル側 (`ChannelSkew`) だけが持つ**。そのチャネルの
  メッセージのうち基準 stamp と対応付けられなかった件数で、`residual.count +
  unmatched_count` = 集計対象になったそのチャネルの件数。フレーム落ちの指標ではない
  (それは `TopicStat.drop_rate`)。グループ側に置かないのは、1 チャネルのフレーム
  落ちが現れず、drop_rate と役割が重なるうえ、基準 stamp ごとの対応付け状態を追う
  実装コストに見合わないため。
- **横断検証 (`validate_time_sync`)**: 宣言だけで分かる矛盾を拾う。単独 trigger_group
  → WARNING、source=carla で `time_sync` が sim 以外 (None は除く) → WARNING、
  source=real で `time_sync=sim` → ERROR。**同じ trigger_group 内で `expected_hz` が
  異なる** (いずれも指定ありの場合) → WARNING (同一トリガなら周期は同じはずで、違うと
  「最も近い基準 stamp」との対応付けが成り立たない)。`time_sync=None` は宣言なしとして source
  整合を問わない。重大度の非対称は §4.6 と同じ。`validate_drive` に組み込み済み。

---

## 5. トピック規約リファレンス (topics.py の要約)

実装の正は topics.py。実車移行時も同じ契約 (source 固有アダプタが吸収)。

### 共通センサ (実車・CARLA 両方)
- カメラ: `<ns>/cam_<pos>/image_raw/compressed` (CompressedImage/jpeg) +
  `camera_info`。frame_id=光学フレーム。image_transport 規約で末尾 `/compressed`
- LiDAR: `<ns>/<ch>/points` (PointCloud2, x/y/z/intensity/ring)。センサフレーム・無補正
- RADAR: 同上。必須 x/y/z/velocity_radial (接近負)。rcs/dynprop は optional
- IMU: orientation 無効 (covariance[0]=-1)。生センサ扱い
- GNSS: NavSatFix

### 車両状態 (共通、CAN 相当)
- `vehicle/drive_state`: AckermannDriveStamped。speed=m/s(後退負), steering_angle=
  rad(左正・前輪実舵角)
- `vehicle/pedals`: JointState。name=`("throttle_pedal","brake_pedal")` 固定、
  position=[0,1]
- `vehicle/reverse`, `vehicle/handbrake`: Bool

### CARLA 特権情報 (Ground Truth、gt 名前空間)
- `gt/ego_odom`: Odometry。pose=map, twist=base_link。trajectory の源泉
- `gt/objects`: 全アクターの 3D BBox。map 座標。型は `vision_msgs/Detection3DArray`。
  `Detection3D.id`=instance_id (`"<route_index>_<carla_actor_id>"`。生存期間中安定・
  ルート内で一意 → nuScenes instance_token に対応づく)。results は実クラス仮説のみ
  (CARLA blueprint の type_id) で score は GT なので常に 1.0。visibility /
  attribute / num_lidar_pts 等は契約に含めず studio がオフライン算出 (§2.1)
- `gt/agent_plan`: Path (PDM-Lite 計画軌跡)
- `gt/depth_<pos>/image`: 32FC1 メートル深度。RGB と光学フレーム共有。**実車に無い**
- `gt/object_attributes`: std_msgs/String に JSON。**記録しない** (後述)
- `/clock`: sim 時刻

### QoS 規約
DDS は publisher と subscriber の QoS が両立しないと接続しないため、契約に含める。
core は ROS 非依存 (§1.1) なので文字列 enum で持ち、recorder のアダプタが
`rclpy.qos.QoSProfile` へ変換する。
- 既定 (`DEFAULT_QOS`): reliability=reliable, history=keep_last, depth=10,
  durability=volatile。センサ・GT・車両状態すべてこれ
- 例外は `/tf_static` のみ (`TRANSIENT_LOCAL_QOS`): depth=1,
  durability=transient_local (late joiner が後から最後の 1 通を受け取れる必要がある)

### 記録しないトピック (`recorded=False`)
publish はされるが bag に記録しないトピック。「契約として存在は認知するが記録対象
ではない」を `TopicContract.recorded` で表す。role (どのソースに存在するか) とは
直交する軸なので独立したフラグにしている。
- `/tf` (動的 tf): `gt/ego_odom` と情報が重複し、リプレイ時の tf 時刻補間問題を
  持ち込むため録らない (§2.6 / frames.py)。`/tf_static` は録る
- `gt/object_attributes`: CARLA ブリッジが将来の拡張余地として publish するが、
  visibility 等は studio の変換パイプラインがオフライン算出する方針なので録らない

validation はこれらを存在確認の対象から外す (`contracts_for_source(...,
recorded_only=True)`) ので、無くても Issue は出ない。逆に bag に入っていたら
設定ミスの兆候として WARNING (`not_recorded_topic_present`) を出す。

### 実車限定 (CLI で REAL_ONLY として追加想定)
GNSS 生観測 (PPK 用)、生 CAN (`can_msgs/Frame`)。DBC 再デコード可能に生も録る。

### CARLA 固有の変換注意
- LiDAR `rotation_frequency` = sim レート (20) に合わせる (1 tick 1 周)
- BBox extent は半寸法 → 2 倍。size 並びは w,l,h
- 全センサ 20Hz 同時トリガ = 同時トリガパターン。ego_pose は sample_data ごとに複製
  (platform では全チャネル `time_sync=sim`・同一 `trigger_group` として宣言する)
- キーフレーム = 10 tick ごと (2Hz)

---

## 6. データ階層とワークフロー (recorder 側、参考)

```
vehicle_type (車種。公称物理パラメータ + CAN デフォルト)
 └─ platform (sensor_rig + vehicle_type。同一構成で収録されたドライブ群)
     └─ vehicle (車両個体。CAN 上書き。1 platform に複数 = フリート運用)
         ├─ drive (1 走行 = nuScenes log と 1:1)
         └─ calibration (1 回 = 複数 calibrated_sensor に展開, 1:N。個体固有)
```
学習データセットの構成 (複数 platform を混ぜて学習に使うか) は studio の責務で
core は関与しない。

この階層に載らない分類軸 (CARLA の `route_id`、実車の収集キャンペーン
`campaign` 等) は、**階層を増やさず manifest の `tags` (自由 KV) で表現する**。
source 固有の概念を正式フィールドにすると他 source で意味を持たないフィールドが
増えるため (§4.9)。studio の検索・フィルタはタグベース。

manifest の `status`: recorded→transferred→verified→imported。recorder は
verified まで書き、imported は studio が catalog へ書き戻す。S3 退避は status と
別軸の `archive_status` (none/archived/glacier)。

platform 定義は studio が編集元、recorder は同期取得 (PlatformProvider 抽象:
LocalFileProvider でスタンドアロンも可)。使用した定義の版を manifest に刻む。

---

## 7. studio の内部表現 (OpenLABEL) との対応 (参考)

studio は Raw 層を **ASAM OpenLABEL (1.0.0) の概念**で保持し、nuScenes は出力形式の
1 つとして扱う。core はこの対応の前提となる規約 (座標系・チャネル名・時刻・同期
宣言) を提供する。studio の実装詳細は studio 側の責務だが、core の変更がこの対応を
壊さないよう要点をここに残す。

### 7.1 なぜ OpenLABEL か / 保持の仕方
- 同期情報・イベント・ODD 等の意味情報を標準の器 (streams の sync、events / actions、
  contexts、オントロジー参照) で持てる。nuScenes は 6 カメラ・固定クラス・2Hz
  キーフレーム前提で、これらを持つ場所が無い
- ASAM ファミリー (OpenSCENARIO / OpenODD) とシナリオ・タグの語彙を揃えられる
- **OpenLABEL の JSON ファイルを内部の保持形式そのものにはしない。** 長い drive を
  1 JSON に入れると巨大で検索できないため、studio は OpenLABEL の概念で正規化した
  DB (PostGIS) に持ち、OpenLABEL JSON は入出力 (交換) 形式とする
- 仕様の自由度が高いので、**shasou プロファイル** (§7.5) で書き方を固定する

### 7.2 座標系の対応
| shasou (core) | OpenLABEL | nuScenes | 備考 |
|---|---|---|---|
| `base_link` | `vehicle-iso8855` (local_cs) | ego | いずれも後軸中心の路面投影・x 前 y 左 z 上。完全一致 |
| センサフレーム (チャネル名小文字) | sensor_cs (名前はチャネル名) | calibrated_sensor | |
| `map` (ego_odom の pose の親) | `map` 系の scene_cs (または map-UTM) | global | **`odom` ではない** |
| (オドメトリ由来の軌跡を表すときのみ) | `odom` (scene_cs) | — | |

- OpenLABEL の `odom` は「ほぼ世界に固定」で ego からの変換が連続であることだけを
  保証する (ドリフトを許す)。nuScenes の global は地図に対して自己位置推定した地図
  座標なので `map` 系に対応させる。CARLA の world (右手系変換済み) は map と odom を兼ねる
- map 系への変換がどの trajectory artifact 由来かを必ず記録する (1 drive 多軌跡: §3 trajectory.py)

### 7.3 フレームとストリーム
OpenLABEL の多ストリーム同期の分類では「異なる周波数・master frame index が 1 本の
ストリームに従う」ケース。ただし基準は「最も遅い」ではなく**基準ストリーム**:

- master frame = 基準 LiDAR の全スイープ (LiDAR が無いリグは基準カメラの全フレーム)。
  CAN / GNSS 等フレームにならない高頻度ストリームは対象外
- nuScenes のキーフレーム (2Hz) は master を間引くのではなく frame_properties の
  印で表す (間引くと sweep を表現できない)
- 他ストリームの対応フレームは**フレームごとにタイムスタンプ付き**で記録する
  (仕様の jitter ケース)。実機は厳密に周期的でないので、フレーム番号の算術で
  対応付けない
- master に対応しないフレーム (図の Camera1 の 0, 2, 3, 5 等) は OpenLABEL に
  現れない。**全フレームの台帳は Raw 層の bag 索引**が持ち、nuScenes の sweeps は
  そこから生成する
- platform の同期宣言 (§2.7) は stream_properties (`stamp_reference` → aperture
  系プロパティ等) に写す

### 7.4 アノテーションの座標系
- **3D アノテーションは基準センサ (master ストリームの LiDAR) の座標系で、master
  フレームの時刻のものとして保持する。** 2D はその画像のカメラ座標系
- 理由は §2.1: 世界座標で持つと、その時点の軌跡とキャリブが焼き込まれ、自己位置
  推定のやり直しやキャリブ差し替えで点群とボックスがずれる。センサ座標なら
  アノテーションは「合わせた点群」に対して正しいまま
- 世界座標 (nuScenes の global、トラックの速度、OpenSCENARIO 出力等) は**出力時に**
  選んだ trajectory / calibration から導出する
- **nuScenes 出力時に `trajectory_id` / `calib_id` を出力記録に残す。** nuscenes-viewer
  から逆流するアノテーションは global 座標なので、同じ軌跡・キャリブで逆変換して
  センサ座標へ戻す (別の軌跡で戻すと静かにずれる)
- OpenLABEL object の uid ⇔ nuScenes instance_token は `derived_token()` で決定的に
  対応付ける (§2.2)。往復で対応が崩れないこと

### 7.5 shasou OpenLABEL プロファイル (要設計: §3 残タスク)
studio の取り込み・出力と外部ツールが共有する規約。少なくとも以下を決める:
- 座標系名 (`vehicle-iso8855` / `map` / `odom` / センサ = チャネル名)。仕様内で
  `geospatial-wgs84` と `geographic-wgs84` の表記揺れがあるので採用名を明記する
- ストリーム名 = チャネル名、基準ストリームの選び方、キーフレームの印のキー
- manifest (weather / location / tags) と ODD 項目を contexts へ写す規則
- events.jsonl の `EventType` → OpenLABEL events / actions の写像

---

## 8. 開発コマンド

```bash
pip install -e ".[dev,io]"     # 開発セットアップ
pytest                          # 全テスト (現在 342 件。io 無しだと 1 件 skip)
python scripts/export_jsonschema.py           # JSON Schema 再生成
python scripts/export_jsonschema.py --check   # 生成物がコードと一致するか
```

依存規律の検証は io extra を**入れない**環境で行う (pyarrow があると空振りする):

```bash
pip install -e ".[dev]"
python scripts/check_dependencies.py
```

変更を入れたら: テストが通ること + JSON Schema 差分ゼロ + §1 の依存規律を確認。
CI (`.github/workflows/ci.yml`) がこの 3 点を push / PR で自動検証する。
