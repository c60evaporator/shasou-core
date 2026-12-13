"""platform 定義スキーマ。

platform は「同一のセンサ構成 (sensor_rig) と車種 (vehicle_type) で収録された
ドライブ群」をグルーピングする単位。studio が編集元 (source of truth) で、
recorder は同期して使う。同一 platform に複数の車両個体 (Vehicle) が属しうる
(フリート運用)。学習データセットの構成 (複数 platform を混ぜて学習に使うか) は
studio の責務であり core は関与しない。

calibration.py との責務分担: ChannelSpec は *構成上の宣言* (設計値・公称値。
期待する内部パラメータモデルの型参照・設計搭載位置・期待レート) を持ち、実測の
歪み係数・実測搭載位置はキャリブレーション 1 回ごとの calibration.py 側が持つ。
宣言と実測の整合照合は validation.py の責務。

車両個体の物理パラメータ・CAN 仕様は vehicle.py (VehicleType / Vehicle) の責務。
platform は車種を vehicle_type (VehicleType への参照 ID) で指すだけ。
"""

from __future__ import annotations

import math
import re
from enum import Enum
from typing import Optional

from pydantic import Field, field_validator, model_validator

from ..constants import channel_modality, is_valid_channel_name
from .common import Modality, Pose, ShasouModel


# trigger_group の命名規約。小文字英字で始まり、小文字英数字とアンダースコアのみ。
# 理由も実装も events.py の source (SOURCE_PATTERN) / manifest.py の tags
# (TAG_KEY_PATTERN) と同じ: 表記揺れ ("front_trigger" / "Front_Trigger") が混ざると
# 同じトリガ組が別グループに割れてしまう。ただし定数は platform.py にローカルに
# 置く — events からの import は「トリガグループがイベント source の規約に従う」
# という誤読を招く (§4.9 で TAG_KEY_PATTERN を manifest に置いたのと同じ判断)。
TRIGGER_GROUP_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


class TimeSyncMethod(str, Enum):
    """チャネルの時刻同期方式 (構成上の宣言。§2.7)。

    「どう同期していたか」という**リグ設計で決まる静的な事実**を宣言する。
    core / recorder は同期処理そのものは行わない (ドライバ / OS の責務)。
    """

    NONE = "none"                  # 同期なし (ホスト受信時刻を stamp にしている等)
    NTP = "ntp"
    PTP = "ptp"                    # gPTP / IEEE 1588
    DEVICE_CLOCK = "device_clock"  # デバイス時計をホスト時刻へ換算 (RealSense global time 等)
    SIM = "sim"                    # CARLA 同期モード (全センサ同一 tick)


class StampReference(str, Enum):
    """header.stamp が取得区間のどの瞬間を指すか (構成上の宣言。§2.7)。

    カメラは露光、LiDAR / RADAR はスキャンの、どの瞬間かを宣言する。stamp を
    書き換えたり補正したりはしない (§2.1)。
    """

    ACQUISITION_START = "acquisition_start"
    ACQUISITION_MID = "acquisition_mid"
    ACQUISITION_END = "acquisition_end"
    HOST_RECEIVE = "host_receive"  # 取得時刻ではなくホスト受信時刻 (同期品質は最低)


class CameraIntrinsicsModel(str, Enum):
    """カメラ内部パラメータの型参照 (構成上の宣言)。

    実測係数は calibration.py (CameraIntrinsics) が持つ。ここでは
    「このカメラのキャリブがどのモデルで表現されるべきか」だけを宣言する。
    """

    PINHOLE_PLUMB_BOB = "pinhole_plumb_bob"  # OpenCV plumb_bob (k1,k2,p1,p2,k3)
    FISHEYE_EQUIDISTANT = "fisheye_equidistant"  # OpenCV fisheye (k1..k4)


# --------------------------------------------------------------------------
# センサ構成
# --------------------------------------------------------------------------


class CameraConfig(ShasouModel):
    """カメラの構成情報 (modality=camera のチャネルのみ)。すべて公称値。"""

    width_px: Optional[int] = Field(default=None, ge=1, description="画像幅 [px]")
    height_px: Optional[int] = Field(default=None, ge=1, description="画像高さ [px]")
    horizontal_fov_rad: Optional[float] = Field(
        default=None, gt=0, le=math.tau,
        description="水平画角 [rad] (公称値)",
    )
    intrinsics_model: Optional[CameraIntrinsicsModel] = Field(
        default=None,
        description="期待する内部パラメータモデル (実測係数は calibration 側)",
    )

    @model_validator(mode="after")
    def _resolution_pair(self) -> "CameraConfig":
        if (self.width_px is None) != (self.height_px is None):
            raise ValueError("解像度は width_px / height_px を両方指定すること")
        return self


class ChannelSpec(ShasouModel):
    """platform の sensor_rig を構成する 1 チャネルの定義。"""

    channel: str = Field(description="正規チャネル名 (CAM_FRONT 等)")
    modality: Modality
    nominal_mount: Optional[Pose] = Field(
        default=None,
        description="base_link 基準の設計搭載位置 (公称値)。カメラは光学フレーム。"
        "実測搭載位置は calibration 側",
    )
    # 期待レートを持てるのはチャネル (= 実センサ) だけ。車両状態トピック
    # (vehicle_drive_state / vehicle_pedals) や gt 系はチャネルに紐づかないので
    # ここでは表現できない。drop_rate が重要なのは主にセンサデータなので当面は
    # これで足りるが、それらのレートも要るようになったら別の持たせ方
    # (topics.py の契約側に持たせる等) を検討する。
    expected_hz: Optional[float] = Field(
        default=None, gt=0,
        description="このチャネルの期待メッセージレート [Hz]。recorder が収録時の "
        "drop_rate 算出に使う。データセットのスペックとして platform 定義で明示する",
    )
    camera: Optional[CameraConfig] = Field(
        default=None,
        description="カメラ構成情報。modality=camera のときのみ指定可",
    )
    # 時刻同期の宣言 (§2.7)。すべて Optional で、既存の platform 定義 (0.5.0 以前)
    # はそのまま読める。宣言は構成上の事実であって計測値ではない (計測は health)。
    time_sync: Optional[TimeSyncMethod] = Field(
        default=None,
        description="このチャネルの時刻同期方式 (gPTP / sim 等)。宣言は任意",
    )
    stamp_reference: Optional[StampReference] = Field(
        default=None,
        description="header.stamp が取得区間のどの瞬間を指すか (露光開始/中央/終了 等)",
    )
    trigger_group: Optional[str] = Field(
        default=None,
        description="同一トリガで取得するチャネルの組 (小文字 snake_case)。"
        "同じ値を持つチャネルが 1 つのトリガグループを成す",
    )
    # グループ共通のトリガ時刻から見た、このチャネルの意図した stamp の位相差 [ns]。
    # **基準チャネルからの相対値ではなくチャネルごとの絶対値**とする (基準チャネルの
    # 選び方に依存させないため)。LiDAR の回転位相に合わせてカメラのトリガをずらす
    # 構成等を表す。skew の残差計算 (health 側) はこの offset を各チャネルから差し引く。
    trigger_phase_offset_ns: Optional[int] = Field(
        default=None,
        description="trigger_group 共通トリガからの意図した位相差 [ns] (チャネルごとの絶対値)。"
        "trigger_group 指定時のみ許可",
    )

    @field_validator("channel")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        if not is_valid_channel_name(v):
            raise ValueError(f"チャネル名が命名規約違反: {v!r}")
        return v

    @field_validator("trigger_group")
    @classmethod
    def _valid_trigger_group(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not TRIGGER_GROUP_PATTERN.match(v):
            raise ValueError(
                f"trigger_group が命名規約違反: {v!r}. "
                "小文字英字で始まり、小文字英数字とアンダースコアのみ許容"
            )
        return v

    @model_validator(mode="after")
    def _camera_config_only_for_camera(self) -> "ChannelSpec":
        if self.camera is not None and self.modality != Modality.CAMERA:
            raise ValueError(
                f"{self.channel}: camera 構成は modality=camera のチャネルのみ "
                f"(宣言: {self.modality.value})"
            )
        return self

    @model_validator(mode="after")
    def _phase_offset_requires_group(self) -> "ChannelSpec":
        # 位相差はトリガグループ共通のトリガ時刻を基準にした値なので、グループの
        # 宣言が無ければ意味を持たない。宣言漏れを静かに通さず弾く。
        if self.trigger_phase_offset_ns is not None and self.trigger_group is None:
            raise ValueError(
                f"{self.channel}: trigger_phase_offset_ns は trigger_group "
                "指定時のみ許可される"
            )
        return self


class Platform(ShasouModel):
    """platform 定義。sensor_rig (チャネル集合) + vehicle_type。

    同一 platform に複数の車両個体 (Vehicle) が属しうる。車種の物理パラメータ
    と CAN 仕様は vehicle.py の VehicleType / Vehicle が持ち、platform は
    vehicle_type で車種を参照するだけ。
    """

    platform_id: str = Field(description="platform ID (フォルダ名と一致)")
    vehicle_type: str = Field(
        description="VehicleType への参照 ID (vehicle.py の VehicleType.vehicle_type_id)",
    )
    sensor_rig: list[ChannelSpec] = Field(
        description="この platform のセンサ構成。実チャネル集合の正",
    )

    def channel_names(self) -> set[str]:
        return {c.channel for c in self.sensor_rig}

    def channels_by_modality(self, modality: Modality) -> list[str]:
        return [c.channel for c in self.sensor_rig if c.modality == modality]

    def trigger_groups(self) -> dict[str, list[ChannelSpec]]:
        """trigger_group ごとのチャネル一覧を返す。

        - 各グループのリストは **sensor_rig の出現順** とし、その **先頭を
          「基準チャネル」** とする。recorder (skew 計測) と studio (bag からの
          正確な算出) が同じ基準でずれを計算できるよう、基準の決め方を core の
          ここ 1 か所だけに置く。sensor_rig を並べ替えると基準も変わるが、
          `trigger_phase_offset_ns` は基準からの相対値ではなくチャネルごとの
          絶対値なので、宣言を書き直す必要は無い。
        - trigger_group を宣言していないチャネルは含めない。
        - **チャネルが 1 つしかないグループも返す** (グループの意味が無い旨の判定は
          validation.py の責務で、ここでは事実をそのまま返す)。

        戻り値は挿入順を保つ dict (キーの初出が sensor_rig 中で早いグループが先)。
        """
        groups: dict[str, list[ChannelSpec]] = {}
        for spec in self.sensor_rig:
            if spec.trigger_group is None:
                continue
            groups.setdefault(spec.trigger_group, []).append(spec)
        return groups

    @field_validator("sensor_rig")
    @classmethod
    def _modality_matches_name(cls, v: list[ChannelSpec]) -> list[ChannelSpec]:
        # 宣言された modality がチャネル名のプレフィックスと矛盾しないこと
        for spec in v:
            inferred = channel_modality(spec.channel)
            if inferred is not None and inferred != spec.modality.value:
                raise ValueError(
                    f"{spec.channel}: 名前が示す modality ({inferred}) と "
                    f"宣言 ({spec.modality.value}) が不一致"
                )
        return v
