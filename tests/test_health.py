import pytest
from pydantic import ValidationError

from shasou_core.schemas.health import (
    DEFAULT_TIMING_BIN_EDGES_NS,
    ChannelSkew,
    DiskStats,
    Histogram,
    TimingStats,
    TopicStat,
    TopicStats,
    TriggerGroupSkew,
)

_T0 = 1752641234512000000
_T1 = _T0 + 60 * 1_000_000_000  # 60 秒後


def _sensor_stat(**overrides):
    data = dict(
        topic_name="/sensing/lidar_top/points",
        channel="LIDAR_TOP",
        message_count=1200,
        expected_hz=20.0,
        measured_hz=19.8,
        drop_rate=0.01,
        first_timestamp=_T0,
        last_timestamp=_T1,
        max_gap_ns=120_000_000,
    )
    data.update(overrides)
    return data


def _stats(**overrides):
    data = dict(
        drive_id="2026-07-16_1030_vehicle01_osaka-umeda",
        duration_ns=60 * 1_000_000_000,
        stats=[TopicStat(**_sensor_stat())],
    )
    data.update(overrides)
    return data


class TestTopicStat:
    def test_sensor_topic_valid(self):
        s = TopicStat(**_sensor_stat())
        assert s.channel == "LIDAR_TOP"
        assert s.drop_rate == pytest.approx(0.01)

    def test_gt_topic_without_optionals(self):
        # gt 系はチャネルに紐づかず、期待レートも決まっていない
        s = TopicStat(
            topic_name="/shasou/gt/objects",
            message_count=1200,
        )
        assert s.channel is None
        assert s.expected_hz is None
        assert s.drop_rate is None
        assert s.first_timestamp is None

    def test_drop_rate_bounds(self):
        # 境界は通す
        assert TopicStat(**_sensor_stat(drop_rate=0.0)).drop_rate == 0.0
        assert TopicStat(**_sensor_stat(drop_rate=1.0)).drop_rate == 1.0
        for bad in (-0.1, 1.1):
            with pytest.raises(ValidationError):
                TopicStat(**_sensor_stat(drop_rate=bad))

    def test_negative_counts_rejected(self):
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(message_count=-1))
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(max_gap_ns=-1))
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(first_timestamp=-1))

    def test_nonpositive_expected_hz_rejected(self):
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(expected_hz=0.0))
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(expected_hz=-20.0))

    def test_measured_hz_zero_allowed(self):
        # 1 件も来なかったトピックは実測 0 Hz でありうる
        assert TopicStat(**_sensor_stat(measured_hz=0.0)).measured_hz == 0.0

    def test_time_order_enforced(self):
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(first_timestamp=_T1, last_timestamp=_T0))

    def test_invalid_channel_name_rejected(self):
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(channel="lidar_top"))
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(channel="FOO_BAR"))

    def test_observed_duration(self):
        assert TopicStat(**_sensor_stat()).observed_duration_ns() == 60 * 10**9
        # 片方でも欠ければ算出しない
        assert TopicStat(**_sensor_stat(last_timestamp=None)).observed_duration_ns() is None
        assert TopicStat(**_sensor_stat(first_timestamp=None)).observed_duration_ns() is None

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            TopicStat(**_sensor_stat(jitter_ns=100))


class TestDiskStats:
    def test_all_optional(self):
        d = DiskStats()
        assert d.min_free_bytes is None

    def test_negative_rejected(self):
        with pytest.raises(ValidationError):
            DiskStats(min_free_bytes=-1)
        with pytest.raises(ValidationError):
            DiskStats(write_error_count=-1)

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            DiskStats(free_pct=0.5)


class TestTopicStats:
    def test_valid(self):
        s = TopicStats(**_stats())
        assert s.schema_version  # 書き込み時の版が既定で入る
        assert s.disk is None

    def test_with_disk(self):
        s = TopicStats(**_stats(disk=DiskStats(
            min_free_bytes=42_000_000_000,
            total_bytes_written=180_000_000_000,
            write_error_count=0,
        )))
        assert s.disk.write_error_count == 0

    def test_duplicate_topic_rejected(self):
        with pytest.raises(ValidationError):
            TopicStats(**_stats(stats=[
                TopicStat(**_sensor_stat()),
                TopicStat(**_sensor_stat(measured_hz=19.5)),
            ]))

    def test_stat_for(self):
        s = TopicStats(**_stats())
        assert s.stat_for("/sensing/lidar_top/points").channel == "LIDAR_TOP"
        assert s.stat_for("/sensing/nonexistent") is None

    def test_empty_stats_allowed(self):
        # 統計が 1 件も無い (計測が回らなかった) 状態も記録できる
        assert TopicStats(**_stats(stats=[])).stats == []

    def test_negative_duration_rejected(self):
        with pytest.raises(ValidationError):
            TopicStats(**_stats(duration_ns=-1))

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            TopicStats(**_stats(cpu_load=0.4))

    def test_json_roundtrip(self):
        s = TopicStats(**_stats(disk=DiskStats(min_free_bytes=42_000_000_000)))
        assert TopicStats.model_validate_json(s.model_dump_json()) == s

    def test_dict_roundtrip(self):
        s = TopicStats(**_stats())
        assert TopicStats.model_validate(s.model_dump()) == s


def _hist(**overrides):
    data = dict(
        bin_edges_ns=list(DEFAULT_TIMING_BIN_EDGES_NS),
        counts=[0] * (len(DEFAULT_TIMING_BIN_EDGES_NS) + 1),
    )
    data.update(overrides)
    return data


class TestHistogram:
    def test_default_edges_are_strictly_increasing(self):
        edges = DEFAULT_TIMING_BIN_EDGES_NS
        assert all(a < b for a, b in zip(edges, edges[1:]))
        # 負側を含む (時計不一致の検出用: §2.7)
        assert edges[0] < 0 and 0 in edges

    def test_valid_histogram(self):
        h = Histogram(bin_edges_ns=[-1_000_000, 0, 1_000_000], counts=[1, 2, 3, 4])
        assert h.total() == 10

    def test_counts_length_is_edges_plus_one(self):
        # 先頭=アンダーフロー、末尾=オーバーフローで +1
        h = Histogram(**_hist())
        assert len(h.counts) == len(h.bin_edges_ns) + 1

    def test_non_monotonic_edges_rejected(self):
        with pytest.raises(ValidationError):
            Histogram(bin_edges_ns=[0, 1_000_000, 500_000], counts=[1, 1, 1, 1])

    def test_equal_edges_rejected(self):
        # 狭義単調増加なので同値も不可
        with pytest.raises(ValidationError):
            Histogram(bin_edges_ns=[0, 0, 1_000_000], counts=[1, 1, 1, 1])

    def test_wrong_counts_length_rejected(self):
        with pytest.raises(ValidationError):
            Histogram(bin_edges_ns=[0, 1_000_000], counts=[1, 1])  # 2 != 3
        with pytest.raises(ValidationError):
            Histogram(bin_edges_ns=[0, 1_000_000], counts=[1, 1, 1, 1])  # 4 != 3

    def test_negative_counts_rejected(self):
        with pytest.raises(ValidationError):
            Histogram(bin_edges_ns=[0, 1_000_000], counts=[1, -1, 1])

    def test_roundtrip(self):
        h = Histogram(**_hist(counts=[1] + [0] * len(DEFAULT_TIMING_BIN_EDGES_NS)))
        assert Histogram.model_validate_json(h.model_dump_json()) == h


class TestTimingStats:
    def test_empty_has_all_none(self):
        t = TimingStats(count=0)
        assert (t.min_ns, t.max_ns, t.mean_ns, t.histogram) == (None, None, None, None)

    def test_populated(self):
        t = TimingStats(count=100, min_ns=-2_000_000, max_ns=8_000_000, mean_ns=1_500_000)
        assert t.min_ns == -2_000_000  # 負の遅延を許す (§2.7)

    def test_with_histogram(self):
        t = TimingStats(
            count=10, min_ns=0, max_ns=5_000_000, mean_ns=1_000_000,
            histogram=Histogram(
                bin_edges_ns=[0, 1_000_000, 10_000_000], counts=[0, 6, 4, 0]),
        )
        assert t.histogram.total() == t.count

    def test_count_zero_with_values_rejected(self):
        with pytest.raises(ValidationError):
            TimingStats(count=0, min_ns=1)
        with pytest.raises(ValidationError):
            TimingStats(count=0, histogram=Histogram(bin_edges_ns=[0], counts=[0, 0]))

    @pytest.mark.parametrize("counts", [[0, 4, 0], [0, 6, 0]])
    def test_histogram_total_must_match_count(self, counts):
        with pytest.raises(ValidationError, match="histogram の合計"):
            TimingStats(
                count=5, min_ns=0, max_ns=10, mean_ns=5,
                histogram=Histogram(bin_edges_ns=[0, 100], counts=counts))

    def test_count_positive_requires_min_max_mean(self):
        with pytest.raises(ValidationError):
            TimingStats(count=5, min_ns=0, max_ns=10)  # mean 欠落

    def test_min_gt_max_rejected(self):
        with pytest.raises(ValidationError):
            TimingStats(count=5, min_ns=10, max_ns=0, mean_ns=5)

    def test_mean_out_of_range_rejected(self):
        with pytest.raises(ValidationError):
            TimingStats(count=5, min_ns=0, max_ns=10, mean_ns=20)
        with pytest.raises(ValidationError):
            TimingStats(count=5, min_ns=0, max_ns=10, mean_ns=-1)

    def test_roundtrip(self):
        t = TimingStats(count=3, min_ns=-1, max_ns=100, mean_ns=50)
        assert TimingStats.model_validate_json(t.model_dump_json()) == t

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            TimingStats(count=0, stddev_ns=1)


class TestStampLatency:
    def test_default_none(self):
        assert TopicStat(**_sensor_stat()).stamp_latency is None

    def test_attached(self):
        s = TopicStat(**_sensor_stat(stamp_latency=TimingStats(
            count=1200, min_ns=-500_000, max_ns=12_000_000, mean_ns=3_000_000)))
        assert s.stamp_latency.min_ns == -500_000

    def test_roundtrip(self):
        s = TopicStat(**_sensor_stat(stamp_latency=TimingStats(
            count=2, min_ns=0, max_ns=10, mean_ns=5)))
        assert TopicStat.model_validate_json(s.model_dump_json()) == s


class TestTriggerGroupSkew:
    def _skew(self):
        return TriggerGroupSkew(
            group="front",
            reference_channel="LIDAR_TOP",
            channels=[
                ChannelSkew(
                    channel="CAM_FRONT",
                    residual=TimingStats(
                        count=600, min_ns=-1_000_000, max_ns=1_000_000, mean_ns=0),
                    unmatched_count=3,
                ),
            ],
        )

    def test_valid(self):
        sk = self._skew()
        assert sk.reference_channel == "LIDAR_TOP"
        assert sk.channels[0].residual.mean_ns == 0  # 符号付き残差

    def test_default_empty_on_topic_stats(self):
        # 宣言された trigger_group が無ければ既定は空
        assert TopicStats(**_stats()).trigger_group_skews == []

    def test_channels_default_empty(self):
        sk = TriggerGroupSkew(group="g", reference_channel="LIDAR_TOP")
        assert sk.channels == []

    def test_group_level_unmatched_count_removed(self):
        # 対応付け不能の件数はチャネル側だけが持つ (§4.11)
        with pytest.raises(ValidationError):
            TriggerGroupSkew(group="g", reference_channel="LIDAR_TOP", unmatched_count=0)

    def test_reference_in_channels_rejected(self):
        with pytest.raises(ValidationError, match="基準チャネル"):
            TriggerGroupSkew(
                group="g", reference_channel="LIDAR_TOP",
                channels=[ChannelSkew(channel="LIDAR_TOP", residual=TimingStats(count=0))])

    def test_duplicate_channels_rejected(self):
        skew = ChannelSkew(channel="CAM_FRONT", residual=TimingStats(count=0))
        with pytest.raises(ValidationError, match="重複"):
            TriggerGroupSkew(
                group="g", reference_channel="LIDAR_TOP", channels=[skew, skew])

    def test_duplicate_groups_rejected(self):
        with pytest.raises(ValidationError, match="重複"):
            TopicStats(**_stats(trigger_group_skews=[self._skew(), self._skew()]))

    def test_invalid_channel_name_rejected(self):
        with pytest.raises(ValidationError):
            ChannelSkew(channel="cam_front", residual=TimingStats(count=0))
        with pytest.raises(ValidationError):
            TriggerGroupSkew(group="g", reference_channel="lidar_top")

    def test_topic_stats_with_skews_roundtrip(self):
        s = TopicStats(**_stats(trigger_group_skews=[self._skew()]))
        assert TopicStats.model_validate_json(s.model_dump_json()) == s

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            TriggerGroupSkew(group="g", reference_channel="LIDAR_TOP", extra=1)


class TestBackwardCompat:
    def test_0_5_0_topic_stats_reads(self):
        # 0.5.0 形式 (stamp_latency / trigger_group_skews 無し) の dict が読める
        legacy = {
            "drive_id": "d1",
            "schema_version": "0.5.0",
            "duration_ns": 60_000_000_000,
            "stats": [{
                "topic_name": "/sensing/lidar_top/points",
                "channel": "LIDAR_TOP",
                "message_count": 1200,
            }],
            "disk": {"min_free_bytes": 42_000_000_000},
        }
        s = TopicStats.model_validate(legacy)
        assert s.schema_version == "0.5.0"  # 書き手の版を上書きしない
        assert s.stats[0].stamp_latency is None
        assert s.trigger_group_skews == []


_TIMING = TimingStats(
    count=3, min_ns=-1, max_ns=100, mean_ns=50,
    histogram=Histogram(bin_edges_ns=[0, 10], counts=[1, 0, 2]))
_CHANNEL_SKEW = ChannelSkew(channel="CAM_FRONT", residual=_TIMING, unmatched_count=2)


@pytest.mark.parametrize("model", [
    _TIMING.histogram,
    _TIMING,
    TimingStats(count=0),
    _CHANNEL_SKEW,
    TriggerGroupSkew(
        group="front", reference_channel="LIDAR_TOP", channels=[_CHANNEL_SKEW]),
    TopicStat(**_sensor_stat(stamp_latency=_TIMING)),
], ids=lambda m: type(m).__name__)
class TestTimingModelsContract:
    """0.6.0 で足した全モデルに共通の契約 (§4.7)。"""

    def test_json_roundtrip(self, model):
        assert type(model).model_validate_json(model.model_dump_json()) == model

    def test_yaml_roundtrip(self, model):
        # YAML 経由と等価な dict 形式での往復
        assert type(model).model_validate(model.model_dump(mode="json")) == model

    def test_unknown_field_rejected(self, model):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            type(model).model_validate({**model.model_dump(), "unknown": 1})
