"""批量交付接口的请求模型。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=1000)]


class DeliveryBatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    csv: Annotated[str, StringConstraints(min_length=1, max_length=2_000_000)]
    batch_id: Annotated[str | None, StringConstraints(min_length=1, max_length=120)] = None
    # 显式单位声明（mm / um / μm / m / cm ...）；缺省由管线自动核实。
    unit: Annotated[str | None, StringConstraints(max_length=32)] = None
    canonical: bool = False


class DeliveryRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    scrape_z: float = Field(default=1.55, ge=0.25, le=4.0)
    batches: list[DeliveryBatchIn] = Field(min_length=1, max_length=200)
    approve: list[Annotated[str, StringConstraints(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=500
    )
    note: Note | None = None


class DeliverySignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keys: list[Annotated[str, StringConstraints(min_length=1, max_length=120)]] = Field(
        min_length=1, max_length=500
    )
    note: Note


class DeliveryRecheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    csv: Annotated[str, StringConstraints(min_length=1, max_length=2_000_000)]
    unit: Annotated[str | None, StringConstraints(max_length=32)] = "mm"
