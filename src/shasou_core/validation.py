"""横断検証 (cross-cutting validation)。

個々のスキーマの field_validator は「そのモデル単体で閉じる」検証を担う。
このモジュールは、複数のスキーマ/成果物をまたいで初めて判定できる整合性を
担う。recorder の起動時検証と studio の取り込み時検証が共通して使う。

主な検証:
1. manifest.sensor_config のチャネル集合 == platform.sensor_rig のチャネル集合
   (命名規約は manifest 単体で済むが、「実在するか」は platform 照合が必要)
2. manifest.calib_id が指す CalibrationSet が platform の全センサを網羅するか
3. manifest.platform が Platform.platform_id と一致するか
4. (bag 検証用) 実トピック集合が source 別トピック契約を満たすか
5. platform の構成宣言 (ChannelSpec) と calibration の実測値が整合するか
6. manifest が指す車両個体 (Vehicle) と所属 platform・ID が整合するか
7. platform の時刻同期宣言が矛盾しないか (トリガグループの構成・source との整合)

設計方針
--------
各検証関数は「例外を投げる」のではなく Issue のリストを返す。呼び出し側が
warning/error を選別し、部分受理 (以前議論した「一部棄却・残り取り込み」) を
実装できるようにするため。重大度は Severity で表す。

2 と 6 は manifest 非依存の *_by_ids 版を持つ。recorder の preflight
(収録開始前検証) は manifest 生成前に定義同士を突き合わせるため、manifest を
作れないまま同じ判定を必要とする。manifest 版は _by_ids 版へ委譲するだけなので、
preflight (recorder) と取り込み (studio) の判定は構造的に分岐しえない。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from .constants import channel_modality
from .schemas.calibration import CalibrationSet
from .schemas.common import DataSource
from .schemas.manifest import DriveManifest
from .schemas.platform import Platform, TimeSyncMethod
from .schemas.vehicle import Vehicle
from .schemas.topics import (
    ALL_CONTRACTS,
    TopicContract,
    TopicRole,
    contracts_for_source,
    resolve_topic_name,
)


class Severity(str, Enum):
    ERROR = "error"      # 取り込み/収録を止めるべき
    WARNING = "warning"  # 記録するが続行可
    INFO = "info"


@dataclass
class Issue:
    severity: Severity
    code: str            # 機械可読な識別子 (例: "channel_mismatch")
    message: str
    context: dict = field(default_factory=dict)


@dataclass
class ValidationResult:
    issues: list[Issue] = field(default_factory=list)

    def add(self, severity: Severity, code: str, message: str, **context) -> None:
        self.issues.append(Issue(severity, code, message, context))

    @property
    def ok(self) -> bool:
        """ERROR が 1 つも無ければ True (WARNING は許容)。"""
        return not any(i.severity == Severity.ERROR for i in self.issues)

    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.ERROR]

    def merge(self, other: "ValidationResult") -> "ValidationResult":
        self.issues.extend(other.issues)
        return self


# --------------------------------------------------------------------------
# 1. manifest x platform: チャネル集合の照合
# --------------------------------------------------------------------------


def validate_manifest_against_platform(
    manifest: DriveManifest, platform: Platform
) -> ValidationResult:
    """manifest の sensor_config が platform の sensor_rig と整合するか。

    - platform_id 不一致 -> ERROR
    - sensor_config にあって sensor_rig に無いチャネル -> ERROR
      (未定義センサのデータ。platform 定義漏れか収録ミス)
    - sensor_rig にあって sensor_config に無いチャネル -> WARNING
      (そのドライブで一部センサが欠測。収録は成立しうる)
    """
    result = ValidationResult()

    if manifest.platform != platform.platform_id:
        result.add(
            Severity.ERROR, "platform_id_mismatch",
            f"manifest.platform ({manifest.platform}) != "
            f"platform.platform_id ({platform.platform_id})",
            manifest_platform=manifest.platform,
            platform_id=platform.platform_id,
        )

    manifest_channels = set(manifest.sensor_config)
    rig_channels = platform.channel_names()

    for ch in sorted(manifest_channels - rig_channels):
        result.add(
            Severity.ERROR, "channel_not_in_rig",
            f"sensor_config のチャネル {ch} が platform の sensor_rig に無い",
            channel=ch,
        )
    for ch in sorted(rig_channels - manifest_channels):
        result.add(
            Severity.WARNING, "channel_missing_in_drive",
            f"sensor_rig のチャネル {ch} がこのドライブの sensor_config に無い "
            "(欠測の可能性)",
            channel=ch,
        )
    return result


# --------------------------------------------------------------------------
# 2. manifest x calibration: キャリブのセンサ網羅性
# --------------------------------------------------------------------------


def validate_calibration_coverage_by_ids(
    platform: Platform,
    calibration: CalibrationSet,
    *,
    calib_id: str,
    vehicle_id: str,
) -> ValidationResult:
    """calib_id が指す CalibrationSet が platform の全センサを網羅するか。

    manifest 非依存版。recorder の preflight (収録開始前検証) は manifest 生成前に
    定義同士を突き合わせるため、ID を直接受ける入口が要る。manifest 版
    (validate_calibration_coverage) はこの関数へ委譲するので、preflight と
    取り込みの判定は構造的に分岐しない。

    calib_id / vehicle_id は「そのドライブが宣言する ID」で、calibration 側の
    実際の値 (calibration.calib_id / calibration.vehicle) と突き合わせる。

    - calib_id 不一致 -> ERROR
    - vehicle 不一致 -> ERROR (他車両のキャリブ誤用。キャリブ値は個体固有)
    - platform の sensor_rig にあって calibration に無いチャネル -> ERROR
      (キャリブ欠落。nuScenes 変換時に calibrated_sensor を作れない)
    - calibration にあって sensor_rig に無いチャネル -> WARNING
    """
    result = ValidationResult()

    if calib_id != calibration.calib_id:
        result.add(
            Severity.ERROR, "calib_id_mismatch",
            f"宣言された calib_id ({calib_id}) != "
            f"calibration.calib_id ({calibration.calib_id})",
        )

    if vehicle_id != calibration.vehicle:
        result.add(
            Severity.ERROR, "calibration_vehicle_mismatch",
            f"宣言された vehicle ({vehicle_id}) != "
            f"calibration.vehicle ({calibration.vehicle})。"
            "キャリブ値は車両個体固有で、他車両へ流用してはならない",
            # context のキーは既存のまま (下流のログ/UI が引いている想定)。
            manifest_vehicle=vehicle_id,
            calibration_vehicle=calibration.vehicle,
        )

    rig_channels = platform.channel_names()
    calib_channels = calibration.channel_names()

    for ch in sorted(rig_channels - calib_channels):
        result.add(
            Severity.ERROR, "calibration_missing",
            f"platform センサ {ch} のキャリブが calib_id={calibration.calib_id} に無い",
            channel=ch,
        )
    for ch in sorted(calib_channels - rig_channels):
        result.add(
            Severity.WARNING, "calibration_extra",
            f"キャリブに platform 外のチャネル {ch} が含まれる",
            channel=ch,
        )
    return result


# 命名について: ID 版を新設し、manifest 版は名前もシグネチャも据え置いて委譲に
# する (_by_ids サフィックス)。ID 版を既存名にして manifest 版を別名に回すと、
# studio や validate_drive の既存呼び出しが ImportError ではなく分かりにくい
# TypeError で落ちる = 静かな破壊的変更になるため。
def validate_calibration_coverage(
    manifest: DriveManifest, platform: Platform, calibration: CalibrationSet
) -> ValidationResult:
    """manifest.calib_id が指す CalibrationSet が platform の全センサを網羅するか。

    manifest から ID を取り出して validate_calibration_coverage_by_ids に委譲する
    だけ。判定の実体はそちらにある。
    """
    return validate_calibration_coverage_by_ids(
        platform, calibration,
        calib_id=manifest.calib_id,
        vehicle_id=manifest.vehicle,
    )


# --------------------------------------------------------------------------
# 3. bag トピック検証 (recorder 起動時 / studio 取り込み時)
# --------------------------------------------------------------------------


# 中核の特権情報。CARLA では trajectory / sample_annotation の源泉であり、
# 欠けるとドライブが変換できない。gt_depth は補助的な深度ラベルなので別扱い。
_CORE_GT_KEYS = frozenset({"gt_ego_odom", "gt_objects", "gt_agent_plan"})

# E2E 学習の行動ラベル (steering / throttle / brake)。欠けると学習に使えない。
# reverse / handbrake は補助フラグなので別扱い。
_REQUIRED_VEHICLE_KEYS = frozenset({"vehicle_drive_state", "vehicle_pedals"})


def _expected_suffixes(channel: str, contract: TopicContract) -> set[str]:
    """契約が固定する期待トピック名の「末尾セグメント」候補を返す。

    名前空間はデプロイ依存 (sensor_config の実名が正) なので決め打ちせず、
    契約が持つ実トピックパスの末尾のみを見る。resolve_topic_name を名前空間なしで
    呼ぶと末尾そのものが得られる (例: "/vehicle/drive_state", "/agent/plan",
    "/gt/depth_cam_front/image")。グローバル契約は名前空間を無視して "/clock" /
    "/tf_static" を返すので、そのまま末尾照合が成立する。

    契約が実トピックパス (contract.topic) を明示的に持つようになったので、以前
    key から末尾を推測していたヒューリスティック ("_" -> "/" 置換の変種) は不要。
    """
    return {resolve_topic_name("", channel, contract)}


def _is_observed(observed_topic_names: set[str], suffixes: set[str]) -> bool:
    return any(t.endswith(s) for t in observed_topic_names for s in suffixes)


def _channels_for(manifest: DriveManifest, contract: TopicContract) -> set[str]:
    """per_channel 契約を展開する対象チャネル (sensor_config を modality で絞る)。"""
    return {
        ch for ch in manifest.sensor_config
        if channel_modality(ch) == contract.modality.value
    }


def _absence_issue(contract: TopicContract) -> tuple[Severity, str]:
    """契約が満たされなかったときの重大度と Issue code。

    「宣言あって実体無し=ERROR、余剰=WARNING」の非対称に加え、契約側が存在を
    要求するトピックのうち、欠けるとドライブが使い物にならないものを ERROR、
    構成・運用で変わりうるものを WARNING とする。
    """
    if contract.key in _CORE_GT_KEYS:
        return Severity.ERROR, "gt_topic_absent"
    if contract.role == TopicRole.GROUND_TRUTH:
        # gt_depth。一部カメラのみ収録する運用がありうる
        return Severity.WARNING, "gt_depth_topic_absent"
    if contract.role == TopicRole.SIM_ONLY:
        return Severity.ERROR, "sim_topic_absent"
    if contract.key in _REQUIRED_VEHICLE_KEYS:
        return Severity.ERROR, "vehicle_topic_absent"
    if contract.role == TopicRole.VEHICLE:
        return Severity.WARNING, "vehicle_aux_topic_absent"
    # imu / gnss / events / tf_static / camera_info。sensor_config は
    # CAM_/LIDAR_/RADAR_ しか宣言できず、rig に実在するか判定できない
    return Severity.WARNING, "sensor_topic_absent"


def validate_observed_topics(
    manifest: DriveManifest,
    observed_topic_names: set[str],
) -> ValidationResult:
    """実際に bag に存在したトピック名が sensor_config と契約に整合するか。

    1. sensor_config で宣言したトピックが bag に無ければ ERROR (収録漏れ)
    2. source 別トピック契約 (contracts_for_source) の過不足。per_channel の
       契約は sensor_config のチャネルを contract.modality で絞って展開する。
       gt_depth は sensor_config に depth チャネルが無い (RGB と光学フレームを
       共有する派生 GT) ため、カメラチャネルに対して展開する
    3. REAL に gt / clock が混入していれば WARNING (異常だが取り込みは可能)
    4. 記録対象外の契約 (recorded=False。/tf、gt/object_attributes) は 1 の
       存在確認から外す。無いのが正常なので Issue を出さない。逆に bag に
       入っていた場合は設定ミスの兆候として WARNING を出す
    """
    result = ValidationResult()
    declared = set(manifest.sensor_config.values())
    for topic in sorted(declared - observed_topic_names):
        result.add(
            Severity.ERROR, "declared_topic_absent",
            f"sensor_config で宣言したトピック {topic} が bag に存在しない",
            topic=topic,
        )

    for contract in contracts_for_source(manifest.source, recorded_only=True):
        severity, code = _absence_issue(contract)
        if contract.per_channel:
            for channel in sorted(_channels_for(manifest, contract)):
                if _is_observed(
                    observed_topic_names, _expected_suffixes(channel, contract)
                ):
                    continue
                result.add(
                    severity, code,
                    f"契約 {contract.key} のトピックがチャネル {channel} 分だけ "
                    "bag に存在しない",
                    contract=contract.key, channel=channel,
                )
        elif not _is_observed(observed_topic_names, _expected_suffixes("", contract)):
            result.add(
                severity, code,
                f"source={manifest.source.value} で期待されるトピック "
                f"{contract.key} が bag に存在しない",
                contract=contract.key,
            )

    # 記録対象外の契約が bag に入っていた場合。データ自体は使えるので ERROR には
    # しないが、bag の肥大やリプレイ時の tf 補間事故につながる設定ミスの兆候
    # なので知らせる。想定外トピックとは別 code にして下流が選別できるようにする。
    for contract in contracts_for_source(manifest.source):
        if contract.recorded:
            continue
        channels = (
            sorted(_channels_for(manifest, contract)) if contract.per_channel else [""]
        )
        for channel in channels:
            if not _is_observed(
                observed_topic_names, _expected_suffixes(channel, contract)
            ):
                continue
            result.add(
                Severity.WARNING, "not_recorded_topic_present",
                f"記録対象外のトピック {contract.key} が bag にある "
                "(recorder の記録設定を確認)",
                contract=contract.key, channel=channel,
            )

    # 記録しない契約も allowed_keys に含める (契約上は存在してよいトピックなので
    # 「そのソースに存在しないはず」の誤検知にしない)。
    allowed_keys = {c.key for c in contracts_for_source(manifest.source)}
    for contract in ALL_CONTRACTS:
        if contract.key in allowed_keys:
            continue
        channels = (
            sorted(_channels_for(manifest, contract)) if contract.per_channel else [""]
        )
        for channel in channels:
            if not _is_observed(
                observed_topic_names, _expected_suffixes(channel, contract)
            ):
                continue
            result.add(
                Severity.WARNING, "unexpected_topic_for_source",
                f"source={manifest.source.value} に存在しないはずのトピック "
                f"{contract.key} が bag にある (role={contract.role.value})",
                contract=contract.key, channel=channel,
            )
    return result


# --------------------------------------------------------------------------
# 4. platform x calibration: 宣言 (構成) と実測の整合
# --------------------------------------------------------------------------


def validate_calibration_against_platform(
    platform: Platform, calibration: CalibrationSet
) -> ValidationResult:
    """ChannelSpec の構成宣言と CalibrationSet の実測値が整合するか。

    - 期待する内部パラメータモデルと実測モデルの不一致 -> ERROR
      (宣言と別モデルでキャリブされている。歪み補正が破綻する)
    - 公称解像度と実測解像度の不一致 -> WARNING
      (運用上ありうるズレ。実測側が正だが宣言の更新漏れを知らせる)

    宣言側が未記入 (None) の項目は照合しない。entry 自体の欠落は
    validate_calibration_coverage の責務なのでここでは重複させない。
    TODO(next): nominal_mount (設計搭載位置) と extrinsics (実測) の乖離検証。
    許容閾値の設計 (並進 [m] / 回転 [rad] をどこで切るか) が必要。
    """
    result = ValidationResult()
    entries = {e.channel: e for e in calibration.entries}

    for spec in platform.sensor_rig:
        entry = entries.get(spec.channel)
        if spec.camera is None or entry is None or entry.intrinsics is None:
            continue

        declared_model = spec.camera.intrinsics_model
        if declared_model is not None and declared_model != entry.intrinsics.model:
            result.add(
                Severity.ERROR, "intrinsics_model_mismatch",
                f"{spec.channel}: platform の宣言モデル ({declared_model.value}) と "
                f"キャリブ実測モデル ({entry.intrinsics.model.value}) が不一致",
                channel=spec.channel,
                declared=declared_model.value,
                measured=entry.intrinsics.model.value,
            )

        declared_size = (spec.camera.width_px, spec.camera.height_px)
        measured_size = (entry.intrinsics.width, entry.intrinsics.height)
        if declared_size[0] is not None and declared_size != measured_size:
            result.add(
                Severity.WARNING, "resolution_mismatch",
                f"{spec.channel}: platform の公称解像度 {declared_size[0]}x"
                f"{declared_size[1]} とキャリブ実測 {measured_size[0]}x"
                f"{measured_size[1]} が不一致",
                channel=spec.channel,
                declared_width=declared_size[0], declared_height=declared_size[1],
                measured_width=measured_size[0], measured_height=measured_size[1],
            )
    return result


# --------------------------------------------------------------------------
# 5. manifest x vehicle: 車両個体の整合
# --------------------------------------------------------------------------


def validate_vehicle_consistency_by_ids(
    vehicle: Vehicle, *, platform_id: str, vehicle_id: str
) -> ValidationResult:
    """宣言された platform / 車両個体 ID と Vehicle 定義が整合するか。

    manifest 非依存版 (preflight 用)。manifest 版はこの関数へ委譲する。
    platform_id / vehicle_id は「そのドライブが宣言する ID」で、定義側の
    vehicle.platform_id / vehicle.vehicle_id と突き合わせる。

    - vehicle.platform_id != platform_id -> ERROR
      (別 platform の車両個体を指している。センサ構成が食い違う)
    - vehicle.vehicle_id != vehicle_id -> ERROR
      (別の車両個体を指している)

    宣言された platform が Platform.platform_id と一致するかは
    validate_manifest_against_platform が担うため、ここでは vehicle 側との
    突き合わせに徹する (宣言側を基準にする)。
    """
    result = ValidationResult()

    if vehicle.platform_id != platform_id:
        result.add(
            Severity.ERROR, "vehicle_platform_mismatch",
            f"vehicle.platform_id ({vehicle.platform_id}) != "
            f"宣言された platform ({platform_id})",
            # context のキーは既存のまま (下流のログ/UI が引いている想定)。
            vehicle_platform_id=vehicle.platform_id,
            manifest_platform=platform_id,
        )

    if vehicle.vehicle_id != vehicle_id:
        result.add(
            Severity.ERROR, "vehicle_id_mismatch",
            f"vehicle.vehicle_id ({vehicle.vehicle_id}) != "
            f"宣言された vehicle ({vehicle_id})",
            vehicle_id=vehicle.vehicle_id,
            manifest_vehicle=vehicle_id,
        )
    return result


def validate_vehicle_consistency(
    manifest: DriveManifest, vehicle: Vehicle
) -> ValidationResult:
    """manifest が指す車両個体と Vehicle 定義が整合するか。

    manifest から ID を取り出して validate_vehicle_consistency_by_ids に委譲する
    だけ。判定の実体はそちらにある。
    """
    return validate_vehicle_consistency_by_ids(
        vehicle, platform_id=manifest.platform, vehicle_id=manifest.vehicle,
    )


# --------------------------------------------------------------------------
# 6. platform x source: 時刻同期の宣言 (§2.7)
# --------------------------------------------------------------------------


def validate_time_sync(platform: Platform, source: DataSource) -> ValidationResult:
    """platform の時刻同期宣言 (§2.7) が source と整合するか。

    宣言は構成上の事実なので (§4.1 の宣言/実測の切り分けと同じ)、ここでは宣言
    だけで判定できる矛盾を拾う。実際に同期できていたかの計測は health の責務。

    - 同じ trigger_group にチャネルが 1 つしかない -> WARNING
      (グループは「同一トリガで取れる複数チャネル」を表すので、単独では意味が無い。
      ただし収録は成立しうるので WARNING)
    - 同じ trigger_group 内で expected_hz が異なる -> WARNING
      (同一トリガなら周期は同じはず。違うと「最も近い基準 stamp」との対応付けが
      成り立たず、skew の値が意味を失う。expected_hz が None のチャネルは比較しない)
    - source=carla で time_sync が sim 以外 -> WARNING
      (CARLA は同期モードで全センサ同一 tick。別方式の宣言は設定ミスの兆候だが、
      宣言が実体とずれているだけで収録データ自体は使える)
    - source=real で time_sync=sim -> ERROR
      (実車に sim 時刻系は存在しない。宣言が根本的に誤っている)

    time_sync が None (未宣言) のチャネルは source 整合を問わない。宣言は任意
    なので (§2.7)、未記入を矛盾とは扱わない。重大度の非対称は §4.6 と同じ考え方
    (「取り込めなくなるもの」= ERROR、「構成・運用で変わりうるもの」= WARNING)。
    """
    result = ValidationResult()

    for group, specs in platform.trigger_groups().items():
        if len(specs) == 1:
            result.add(
                Severity.WARNING, "trigger_group_singleton",
                f"trigger_group {group!r} にチャネルが 1 つしかない "
                f"({specs[0].channel})。グループの意味が無い",
                trigger_group=group, channel=specs[0].channel,
            )

        rates = {
            s.channel: s.expected_hz for s in specs if s.expected_hz is not None
        }
        if len(set(rates.values())) > 1:
            detail = ", ".join(f"{ch}={hz}" for ch, hz in rates.items())
            result.add(
                Severity.WARNING, "trigger_group_rate_mismatch",
                f"trigger_group {group!r} 内で expected_hz が異なる ({detail})。"
                "同一トリガなら周期は同じはず",
                trigger_group=group, expected_hz=rates,
            )

    for spec in platform.sensor_rig:
        if spec.time_sync is None:
            continue
        if source == DataSource.CARLA and spec.time_sync != TimeSyncMethod.SIM:
            result.add(
                Severity.WARNING, "time_sync_not_sim_in_carla",
                f"{spec.channel}: source=carla だが time_sync="
                f"{spec.time_sync.value} (sim 以外)",
                channel=spec.channel, time_sync=spec.time_sync.value,
            )
        elif source == DataSource.REAL and spec.time_sync == TimeSyncMethod.SIM:
            result.add(
                Severity.ERROR, "time_sync_sim_in_real",
                f"{spec.channel}: source=real に time_sync=sim は不正 "
                "(実車に sim 時刻系は存在しない)",
                channel=spec.channel,
            )
    return result


# --------------------------------------------------------------------------
# 統合エントリポイント
# --------------------------------------------------------------------------


def validate_drive(
    manifest: DriveManifest,
    platform: Platform,
    calibration: CalibrationSet | None = None,
    observed_topic_names: set[str] | None = None,
    vehicle: Vehicle | None = None,
) -> ValidationResult:
    """1 ドライブの取り込み前検証をまとめて実行する。

    studio の取り込み時に呼ぶ想定。calibration / observed_topic_names /
    vehicle が与えられれば該当検証も回す。ok が False (ERROR あり) なら取り込みを
    保留し、issues を記録する (以前議論した部分受理はこの結果を見て呼び出し側が判断)。
    """
    result = validate_manifest_against_platform(manifest, platform)
    result.merge(validate_time_sync(platform, manifest.source))
    if calibration is not None:
        result.merge(validate_calibration_coverage(manifest, platform, calibration))
        result.merge(validate_calibration_against_platform(platform, calibration))
    if observed_topic_names is not None:
        result.merge(validate_observed_topics(manifest, observed_topic_names))
    if vehicle is not None:
        result.merge(validate_vehicle_consistency(manifest, vehicle))
    return result
