"""収録の健全性スキーマ (health/topic_stats.json)。

recorder が収録中に計測した、トピックごとの受信状況を記録する。後から
「この収録は健全だったか」を検証する材料になり、studio の取り込み時の品質
フィルタと recorder のヘルスモニタ表示が参照する。

これも bag からの派生物で、正は bag 側 (§2.1)。統計はいつでも bag から
再計測できるので、ここに記録された値と bag が食い違う場合は bag が正。

単位規約
--------
- 時刻・間隔: エポックからのナノ秒整数 (TimestampNs)。§2 の時刻規約に従う
- レート:     Hz
- 割合:       0.0〜1.0 の float
- サイズ:     バイト

判定を持たない器
----------------
このモジュールは計測値の器に徹し、「健全か否か」の判定は持たない。閾値は
platform や運用で変わるうえ、判定を core に置くと閾値の変更が
SCHEMA_VERSION の更新を伴ってしまう。良否判断は呼び出し側 (recorder の
ヘルスモニタ / studio の取り込みフィルタ) の責務。
"""

from __future__ import annotations

from typing import Optional

from pydantic import Field, field_validator, model_validator

from ..constants import is_valid_channel_name
from ..version import SCHEMA_VERSION
from .common import ShasouModel, TimestampNs

# タイミング統計の既定ビン境界 [ns] (対数スケール、負側を含む)。
#
# recorder はオンライン累積 (O(1) メモリ) でヒストグラムを埋めるので、分位点は
# 全サンプルを保持せず固定ビンで近似する。**負側も含める**のが肝で、受信遅延や
# トリガずれが負になるのは「時計が合っていない」「ドライバが受信時刻を stamp に
# している」「PTP が外れた」といった異常の兆候であり、それを検出するための値だから
# 捨ててはいけない (§2.7)。
#
# この定数はあくまで既定値。実際に使われた境界は Histogram.bin_edges_ns が
# ファイル自身に持つ (自己記述的) ので、将来ここを変えても過去のファイルは
# 自分の境界で正しく解釈できる。
DEFAULT_TIMING_BIN_EDGES_NS: tuple[int, ...] = (
    -1_000_000_000,   # -1 s
    -100_000_000,     # -100 ms
    -10_000_000,      # -10 ms
    -1_000_000,       # -1 ms
    0,
    100_000,          # 100 us
    1_000_000,        # 1 ms
    2_000_000,        # 2 ms
    5_000_000,        # 5 ms
    10_000_000,       # 10 ms
    20_000_000,       # 20 ms
    50_000_000,       # 50 ms
    100_000_000,      # 100 ms
    200_000_000,      # 200 ms
    500_000_000,      # 500 ms
    1_000_000_000,    # 1 s
)


class Histogram(ShasouModel):
    """固定ビンのヒストグラム (オンライン累積で埋める。全サンプルは保持しない)。

    bin_edges_ns をファイル自身が持つ (自己記述的)。既定ビン
    (DEFAULT_TIMING_BIN_EDGES_NS) を将来変えても、過去のファイルは自分の境界で
    解釈できる。
    """

    bin_edges_ns: list[int] = Field(
        description="ビン境界 [ns]。狭義単調増加。負値も許す (§2.7)",
    )
    counts: list[int] = Field(
        description="各ビンの件数。長さ = len(bin_edges_ns)+1。"
        "先頭 = 最初の境界未満 (アンダーフロー)、末尾 = 最後の境界以上 (オーバーフロー)。"
        "中間のビンは下端を含み上端を含まない",
    )

    @field_validator("bin_edges_ns")
    @classmethod
    def _strictly_increasing(cls, v: list[int]) -> list[int]:
        if any(b <= a for a, b in zip(v, v[1:])):
            raise ValueError("bin_edges_ns は狭義単調増加であること")
        return v

    @model_validator(mode="after")
    def _counts_consistent(self) -> "Histogram":
        if len(self.counts) != len(self.bin_edges_ns) + 1:
            raise ValueError(
                f"counts の長さ ({len(self.counts)}) は "
                f"len(bin_edges_ns)+1 ({len(self.bin_edges_ns) + 1}) に一致すること"
            )
        if any(c < 0 for c in self.counts):
            raise ValueError("counts は非負整数であること")
        return self

    def total(self) -> int:
        """全ビンの合計件数。"""
        return sum(self.counts)


class TimingStats(ShasouModel):
    """時間差 (受信遅延・トリガずれ等) のオンライン統計。

    時刻は ns 整数の規約に従い (§2 単位規約)、mean も丸めた int で持つ。受信遅延や
    ずれは負にもなりうる (§2.7) ので min/max/mean に下限は課さない。

    count=0 (サンプルが 1 件も無い) のときは min/max/mean/histogram をすべて None に
    する。count>0 のときは min/max/mean が必須 (histogram は任意)。histogram を
    持つ場合、その合計件数は count と一致する。

    これらは良否判定 (§4.4) ではなく、値どうしが矛盾しないことの検査。矛盾した
    計測値は書き手のバグなので受け付けない。
    """

    count: int = Field(ge=0, description="サンプル数")
    min_ns: Optional[int] = Field(default=None, description="最小値 [ns] (負もありうる)")
    max_ns: Optional[int] = Field(default=None, description="最大値 [ns]")
    mean_ns: Optional[int] = Field(
        default=None, description="平均値 [ns] (ns 整数へ丸め)",
    )
    histogram: Optional[Histogram] = Field(
        default=None, description="分布 (固定ビン)。保持しない運用なら None",
    )

    @model_validator(mode="after")
    def _consistency(self) -> "TimingStats":
        present = (self.min_ns, self.max_ns, self.mean_ns)
        if self.count == 0:
            if any(x is not None for x in present) or self.histogram is not None:
                raise ValueError(
                    "count=0 のとき min_ns/max_ns/mean_ns/histogram は None"
                )
            return self
        if any(x is None for x in present):
            raise ValueError("count>0 のとき min_ns/max_ns/mean_ns は必須")
        if self.min_ns > self.max_ns:
            raise ValueError(f"min_ns ({self.min_ns}) > max_ns ({self.max_ns})")
        if not (self.min_ns <= self.mean_ns <= self.max_ns):
            raise ValueError("mean_ns が [min_ns, max_ns] の範囲外")
        if self.histogram is not None and self.histogram.total() != self.count:
            raise ValueError(
                f"histogram の合計 ({self.histogram.total()}) が "
                f"count ({self.count}) と一致しない"
            )
        return self


class TopicStat(ShasouModel):
    """1 トピック分の受信統計。

    計測不能な項目は None にする (メッセージ 0 件で平均レートが出せない、
    gt 系で契約上の期待レートが決まっていない、など)。
    """

    topic_name: str = Field(description="実トピック名 (manifest の値と対応)")
    channel: Optional[str] = Field(
        default=None,
        description="対応する正規チャネル名。gt 系・車両状態など、チャネルに"
        "紐づかないトピックは None",
    )
    message_count: int = Field(ge=0, description="受信メッセージ総数")
    expected_hz: Optional[float] = Field(
        default=None, gt=0, description="期待レート [Hz]。不明なら None",
    )
    measured_hz: Optional[float] = Field(
        default=None, ge=0,
        description="実測平均レート [Hz]。0/1 件で算出できなければ None",
    )
    drop_rate: Optional[float] = Field(
        default=None, ge=0, le=1,
        description="推定ドロップ率 (期待に対する取りこぼし割合)。"
        "expected_hz が無ければ算出できず None",
    )
    first_timestamp: Optional[TimestampNs] = Field(
        default=None, description="最初の受信時刻 [ns]。0 件なら None",
    )
    last_timestamp: Optional[TimestampNs] = Field(
        default=None, description="最後の受信時刻 [ns]。0 件なら None",
    )
    max_gap_ns: Optional[int] = Field(
        default=None, ge=0,
        description="最大受信間隔 [ns]。瞬間的な欠落の検出用",
    )
    stamp_latency: Optional[TimingStats] = Field(
        default=None,
        description="受信時刻 (bag の記録時刻 log_time) − header.stamp の統計 [ns]。"
        "header.stamp を持つトピックのみ。負値や大きな定数オフセットは時計不一致の"
        "兆候なので捨てずに残す (§2.7)",
    )

    @field_validator("channel")
    @classmethod
    def _valid_channel(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not is_valid_channel_name(v):
            raise ValueError(f"チャネル名が命名規約違反: {v!r}")
        return v

    @model_validator(mode="after")
    def _check_time_order(self) -> "TopicStat":
        if (
            self.first_timestamp is not None
            and self.last_timestamp is not None
            and self.last_timestamp < self.first_timestamp
        ):
            raise ValueError("last_timestamp < first_timestamp")
        return self

    def observed_duration_ns(self) -> Optional[int]:
        """最初と最後の受信の間隔 [ns]。どちらか欠けていれば None。"""
        if self.first_timestamp is None or self.last_timestamp is None:
            return None
        return self.last_timestamp - self.first_timestamp


class DiskStats(ShasouModel):
    """収録中のディスク状況。収録失敗の兆候を残す。すべて任意。"""

    min_free_bytes: Optional[int] = Field(
        default=None, ge=0, description="収録中の空き容量の最小値 [bytes]",
    )
    total_bytes_written: Optional[int] = Field(
        default=None, ge=0, description="書き込み総量 [bytes]",
    )
    write_error_count: Optional[int] = Field(
        default=None, ge=0, description="書き込みエラー回数",
    )


class ChannelSkew(ShasouModel):
    """トリガグループ内の 1 チャネルの、基準チャネルに対する stamp ずれ。

    unmatched_count は、このチャネルのメッセージのうち基準 stamp と対応付けられ
    なかった件数。residual.count + unmatched_count = 集計対象になったこのチャネルの
    件数となる。

    **フレーム落ちの指標ではない。** 落ちたフレームはメッセージ自体が無く、どちらの
    件数にも現れない。フレーム落ちは TopicStat.drop_rate で見る。
    """

    channel: str = Field(description="対象チャネル名")
    residual: TimingStats = Field(
        description="残差 (stamp_ch − offset_ch) − (stamp_ref − offset_ref) の統計 [ns]。"
        "符号付き。trigger_phase_offset_ns が None のチャネルは offset=0 とみなす",
    )
    unmatched_count: int = Field(
        default=0, ge=0,
        description="このチャネルのメッセージのうち、基準 stamp と対応付けられなかった"
        "件数。residual.count との和が集計対象の件数。フレーム落ちの指標ではない "
        "(それは TopicStat.drop_rate)",
    )

    @field_validator("channel")
    @classmethod
    def _valid_channel(cls, v: str) -> str:
        if not is_valid_channel_name(v):
            raise ValueError(f"チャネル名が命名規約違反: {v!r}")
        return v


class TriggerGroupSkew(ShasouModel):
    """1 トリガグループ内の、基準チャネルに対する各チャネルの stamp ずれ。

    基準チャネルは platform の `Platform.trigger_groups()` が返すリストの先頭
    (= sensor_rig の出現順先頭)。residual の定義は ChannelSkew を参照。

    **recorder が埋める値は近似**で、収録中に直近数件のリングバッファで基準との
    対応付けをした結果にすぎない。**正確な値は studio が取り込み時に bag から
    算出する** (一次データである bag が正: §2.1)。

    ここで検査するのはファイル単体で分かる矛盾だけ。channels が実際にそのグループの
    メンバーか等、platform との突き合わせは validation.py の責務。
    """

    group: str = Field(description="trigger_group 名 (platform の宣言と対応)")
    reference_channel: str = Field(description="基準チャネル (グループ先頭)")
    channels: list[ChannelSkew] = Field(
        default_factory=list,
        description="基準チャネルを除く各チャネルの残差統計",
    )

    @field_validator("reference_channel")
    @classmethod
    def _valid_reference(cls, v: str) -> str:
        if not is_valid_channel_name(v):
            raise ValueError(f"reference_channel が命名規約違反: {v!r}")
        return v

    @model_validator(mode="after")
    def _channels_consistent(self) -> "TriggerGroupSkew":
        names = [c.channel for c in self.channels]
        if self.reference_channel in names:
            raise ValueError(
                f"基準チャネル {self.reference_channel} 自身が channels に含まれている"
            )
        duplicated = sorted({n for n in names if names.count(n) > 1})
        if duplicated:
            raise ValueError(f"同一チャネルの残差が重複している: {duplicated}")
        return self


class TopicStats(ShasouModel):
    """topic_stats.json 全体。1 ドライブ分の収録健全性。"""

    drive_id: str
    schema_version: str = Field(
        default=SCHEMA_VERSION,
        description="書き込み時の shasou-core スキーマ版",
    )
    duration_ns: int = Field(ge=0, description="収録全体の長さ [ns]")
    stats: list[TopicStat] = Field(description="トピックごとの受信統計")
    disk: Optional[DiskStats] = None
    trigger_group_skews: list[TriggerGroupSkew] = Field(
        default_factory=list,
        description="トリガグループごとの stamp ずれ (基準チャネル基準)。"
        "宣言された trigger_group が無ければ空",
    )

    @field_validator("stats")
    @classmethod
    def _unique_topics(cls, v: list[TopicStat]) -> list[TopicStat]:
        seen: set[str] = set()
        duplicated: set[str] = set()
        for s in v:
            if s.topic_name in seen:
                duplicated.add(s.topic_name)
            seen.add(s.topic_name)
        if duplicated:
            raise ValueError(
                f"同一トピックの統計が重複している: {sorted(duplicated)}"
            )
        return v

    @field_validator("trigger_group_skews")
    @classmethod
    def _unique_groups(cls, v: list[TriggerGroupSkew]) -> list[TriggerGroupSkew]:
        names = [s.group for s in v]
        duplicated = sorted({n for n in names if names.count(n) > 1})
        if duplicated:
            raise ValueError(f"同一トリガグループのずれが重複している: {duplicated}")
        return v

    def stat_for(self, topic_name: str) -> Optional[TopicStat]:
        """トピック名で統計を引く。無ければ None。"""
        for s in self.stats:
            if s.topic_name == topic_name:
                return s
        return None
