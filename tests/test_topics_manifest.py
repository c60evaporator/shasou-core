import pytest
from pydantic import ValidationError

from shasou_core.schemas.common import DataSource
from shasou_core.schemas.manifest import (
    ArchiveStatus,
    DriveManifest,
    DriveStatus,
    EgoPoseBackend,
)
from shasou_core.schemas.topics import (
    DEFAULT_QOS,
    PEDAL_JOINT_NAMES,
    TRANSIENT_LOCAL_QOS,
    QosDurability,
    QosHistory,
    QosProfile,
    QosReliability,
    RosType,
    TopicRole,
    contracts_for_source,
    resolve_topic_name,
    CAMERA_IMAGE,
    CLOCK,
    GNSS_FIX,
    GT_AGENT_PLAN,
    GT_DEPTH_IMAGE,
    GT_EGO_ODOM,
    GT_OBJECTS,
    RADAR_POINTS,
    TF_STATIC,
    VEHICLE_DRIVE_STATE,
)


class TestTopicSets:
    def test_carla_includes_gt_excludes_nothing_real_only(self):
        contracts = contracts_for_source(DataSource.CARLA)
        roles = {c.role for c in contracts}
        assert TopicRole.GROUND_TRUTH in roles
        assert TopicRole.SIM_ONLY in roles
        assert TopicRole.REAL_ONLY not in roles

    def test_real_excludes_gt_and_sim(self):
        contracts = contracts_for_source(DataSource.REAL)
        roles = {c.role for c in contracts}
        assert TopicRole.GROUND_TRUTH not in roles
        assert TopicRole.SIM_ONLY not in roles

    def test_gt_objects_is_detection3d_array(self):
        # 契約は CARLA ブリッジの実装 (vision_msgs) に合わせる
        assert GT_OBJECTS.ros_type == RosType.DETECTION3D_ARRAY
        assert GT_OBJECTS.ros_type.value == "vision_msgs/msg/Detection3DArray"

    def test_radar_required_fields(self):
        required = [f.name for f in RADAR_POINTS.point_fields if f.required]
        assert "velocity_radial" in required
        # rcs/dynprop は optional
        opt = [f.name for f in RADAR_POINTS.point_fields if not f.required]
        assert "rcs" in opt


class TestQos:
    def test_default_profile(self):
        # publisher (CARLA ブリッジ) の実設定。subscriber はこれに合わせる
        assert DEFAULT_QOS.reliability == QosReliability.RELIABLE
        assert DEFAULT_QOS.history == QosHistory.KEEP_LAST
        assert DEFAULT_QOS.depth == 10
        assert DEFAULT_QOS.durability == QosDurability.VOLATILE

    def test_tf_static_is_the_exception(self):
        assert TF_STATIC.qos == TRANSIENT_LOCAL_QOS
        assert TF_STATIC.qos.durability == QosDurability.TRANSIENT_LOCAL
        assert TF_STATIC.qos.depth == 1

    def test_normal_contracts_use_default(self):
        assert CAMERA_IMAGE.qos == DEFAULT_QOS
        others = [
            c for c in contracts_for_source(DataSource.CARLA) if c.key != "tf_static"
        ]
        assert all(c.qos == DEFAULT_QOS for c in others)

    def test_profile_is_frozen_and_strict(self):
        p = QosProfile()
        with pytest.raises(ValidationError):
            p.depth = 5
        with pytest.raises(ValidationError):
            QosProfile(depth=0)          # keep_last のキュー長は 1 以上
        with pytest.raises(ValidationError):
            QosProfile(deadline_ms=100)  # 未知フィールドは拒否


class TestNotRecordedTopics:
    def _keys(self, source, **kwargs):
        return {c.key for c in contracts_for_source(source, **kwargs)}

    def test_carla_includes_not_recorded_contracts(self):
        # 契約としては認知する (validation の誤検知を防ぐため)
        keys = self._keys(DataSource.CARLA)
        assert {"tf", "gt_object_attributes"} <= keys

    def test_recorded_only_excludes_them(self):
        keys = self._keys(DataSource.CARLA, recorded_only=True)
        assert "tf" not in keys and "gt_object_attributes" not in keys
        # 録るトピックは残る
        assert "tf_static" in keys and "gt_ego_odom" in keys

    def test_real_has_tf_but_not_gt_attributes(self):
        # role によるソース別フィルタは従来どおり効く
        keys = self._keys(DataSource.REAL)
        assert "tf" in keys
        assert "gt_object_attributes" not in keys

    def test_recorded_flag_defaults_true(self):
        assert CAMERA_IMAGE.recorded is True


class TestTopicNames:
    def test_camera_image_name(self):
        n = resolve_topic_name("/shasou", "CAM_FRONT", CAMERA_IMAGE)
        assert n == "/shasou/cam_front/image_raw/compressed"

    def test_depth_goes_under_gt(self):
        n = resolve_topic_name("/shasou", "CAM_FRONT", GT_DEPTH_IMAGE)
        assert n == "/shasou/gt/depth_cam_front/image"

    def test_non_per_channel_uses_explicit_topic(self):
        # 実トピックは key から導出できない (agent/plan は gt_agent_plan と一致しない)
        assert (
            resolve_topic_name("/shasou", "", VEHICLE_DRIVE_STATE)
            == "/shasou/vehicle/drive_state"
        )
        assert resolve_topic_name("/shasou", "", GT_EGO_ODOM) == "/shasou/gt/ego_odom"
        assert resolve_topic_name("/shasou", "", GT_AGENT_PLAN) == "/shasou/agent/plan"
        assert resolve_topic_name("/shasou", "", GNSS_FIX) == "/shasou/gnss/fix"

    def test_global_topics_ignore_namespace(self):
        # clock / tf_static は名前空間の外に立つ
        assert resolve_topic_name("/shasou", "", CLOCK) == "/clock"
        assert resolve_topic_name("/sensing", "", CLOCK) == "/clock"
        assert resolve_topic_name("/shasou", "", TF_STATIC) == "/tf_static"

    def test_non_per_channel_contract_requires_topic(self):
        # ガードレール: 非 per_channel で topic 未設定は import/構築時に弾く
        from shasou_core.schemas.common import Modality
        from shasou_core.schemas.topics import RosType, TopicContract, TopicRole

        with pytest.raises(ValidationError):
            TopicContract(
                key="oops", ros_type=RosType.BOOL,
                modality=Modality.VEHICLE, role=TopicRole.VEHICLE,
            )

    def test_pedal_names_fixed(self):
        assert PEDAL_JOINT_NAMES == ("throttle_pedal", "brake_pedal")


def _base_manifest(**overrides):
    data = dict(
        drive_id="2026-07-16_1030_vehicle01_osaka-umeda",
        uuid="7f3a0000000000000000000000000000",
        source=DataSource.REAL,
        platform="platform_lincoln_6cam-lidar",
        vehicle="vehicle01",
        ego_pose_backend=EgoPoseBackend.PPK_INS,
        calib_id="calib_v003_2026-07-01",
        date_captured="2026-07-16",
        location="osaka-umeda",
        recorder_version="v1.2.0",
        sensor_config={"LIDAR_TOP": "/sensing/lidar_top/points",
                       "CAM_FRONT": "/sensing/cam_front/image_raw/compressed"},
    )
    data.update(overrides)
    return data


class TestManifest:
    def test_valid_real_manifest(self):
        m = DriveManifest(**_base_manifest())
        assert m.status == DriveStatus.RECORDED
        assert m.archive_status == ArchiveStatus.NONE

    def test_malformed_channel_rejected(self):
        # プレフィックス無し・小文字は命名規約違反
        with pytest.raises(ValidationError):
            DriveManifest(**_base_manifest(sensor_config={"FOO_BAR": "/x"}))
        with pytest.raises(ValidationError):
            DriveManifest(**_base_manifest(sensor_config={"cam_front": "/x"}))

    def test_non_nuscenes_channel_accepted(self):
        # 7 台目や独自 RADAR 名など、命名規約を満たせば manifest 段階では通る
        # (platform sensor_rig との一致は validation.py の責務)
        m = DriveManifest(**_base_manifest(sensor_config={
            "CAM_FRONT_EXTRA": "/sensing/cam_front_extra/image_raw/compressed",
            "RADAR_REAR_LEFT": "/sensing/radar_rear_left/points",
        }))
        assert "CAM_FRONT_EXTRA" in m.sensor_config

    def test_carla_requires_gt_backend(self):
        with pytest.raises(ValidationError):
            DriveManifest(**_base_manifest(
                source=DataSource.CARLA, ego_pose_backend=EgoPoseBackend.PPK_INS))

    def test_carla_gt_backend_ok(self):
        m = DriveManifest(**_base_manifest(
            source=DataSource.CARLA, ego_pose_backend=EgoPoseBackend.CARLA_GT))
        assert m.source == DataSource.CARLA

    def test_real_rejects_carla_gt(self):
        with pytest.raises(ValidationError):
            DriveManifest(**_base_manifest(
                ego_pose_backend=EgoPoseBackend.CARLA_GT))

    def test_schema_compat(self):
        m = DriveManifest(**_base_manifest(schema_version="0.9.9"))
        assert m.is_schema_compatible("0.1.0")  # 同 MAJOR 0
        assert not m.is_schema_compatible("1.0.0")

    def test_yaml_roundtrip(self):
        m = DriveManifest(**_base_manifest())
        restored = DriveManifest.model_validate(m.model_dump())
        assert restored == m


class TestManifestTags:
    def test_default_is_empty_dict(self):
        assert DriveManifest(**_base_manifest()).tags == {}

    def test_default_is_not_shared(self):
        # default_factory なのでインスタンス間で共有されない
        a = DriveManifest(**_base_manifest())
        b = DriveManifest(**_base_manifest())
        a.tags["route_id"] = "town12_route003"
        assert b.tags == {}

    def test_source_specific_tags_accepted(self):
        # source 固有の概念は正式フィールドにせず tags で吸収する
        carla = DriveManifest(**_base_manifest(
            source=DataSource.CARLA, ego_pose_backend=EgoPoseBackend.CARLA_GT,
            tags={"route_id": "town12_route003"}))
        real = DriveManifest(**_base_manifest(tags={"campaign": "2026summer_rain"}))
        assert carla.tags["route_id"] == "town12_route003"
        assert real.tags["campaign"] == "2026summer_rain"

    def test_roundtrip(self):
        m = DriveManifest(**_base_manifest(
            tags={"route_id": "town12_route003", "campaign": "2026summer_rain"}))
        assert DriveManifest.model_validate(m.model_dump()) == m
        assert DriveManifest.model_validate_json(m.model_dump_json()) == m

    @pytest.mark.parametrize(
        "key", ["Route_ID", "route id", "1st", "route-id", "_route", ""])
    def test_malformed_key_rejected(self, key):
        # 表記揺れを弾いて studio のタグ検索を効かせる
        with pytest.raises(ValidationError):
            DriveManifest(**_base_manifest(tags={key: "x"}))

    def test_value_is_free_text(self):
        # 制約はキーのみ。値は自由文字列
        m = DriveManifest(**_base_manifest(tags={
            "note": "雨天 / 夜間 (route #3)", "empty": ""}))
        assert m.tags["note"] == "雨天 / 夜間 (route #3)"
