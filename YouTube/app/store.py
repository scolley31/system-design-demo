"""Video metadata（DynamoDB；compose 連 DynamoDB Local）。PDF：~1M uploads/day → 一年 ~365M 列 → 可水平分割的 NoSQL。

表（前綴 DYNAMO_TABLE_PREFIX）：
- videos   video_id (PK)                    | title, description, uploader, status, 上傳資訊, 轉碼結果, views
           GSI by_created：feed (PK，常數 "v") + created_at (SK) → 首頁「最新影片」
- parts    video_id (PK) + part_number (SK) | etag, size（可續傳上傳：server 記錄每個 chunk 的狀態，PDF 深入探討 2）
- tasks    video_id (PK) + task (SK)        | DAG 每個節點的狀態（給 UI 畫進度；真正的編排狀態在 Temporal）

status：UPLOADING → UPLOADED → QUEUED（trigger 收到事件）→ PROCESSING → READY（或 FAILED）；上傳中放棄 → ABORTED

boto3 是阻塞 I/O：呼叫端用 run_db() 丟到 thread pool。
"""
import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from .config import DYNAMO_ENDPOINT, DYNAMO_TABLE_PREFIX

_executor = ThreadPoolExecutor(max_workers=32, thread_name_prefix="db")

# name: (pk, pk_type, sk, sk_type)
TABLES = {
    "videos": ("video_id", "S", None, None),
    "parts": ("video_id", "S", "part_number", "N"),
    "tasks": ("video_id", "S", "task", "S"),
}
FEED_PK = "v"   # 單一 partition 的 feed 索引：demo 規模夠用；正式版要分桶（feed#0..N）避免熱 partition


async def run_db(fn, *args, **kw):
    return await asyncio.get_running_loop().run_in_executor(_executor, lambda: fn(*args, **kw))


def now_ms() -> int:
    return int(time.time() * 1000)


class StatusConflict(Exception):
    """條件更新失敗：目前狀態不是預期的（例如重複的上傳完成事件）。"""


def _to_dynamo(v):
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _to_dynamo(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_to_dynamo(x) for x in v]
    return v


def _from_dynamo(v):
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: _from_dynamo(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_from_dynamo(x) for x in v]
    return v


class DynamoStore:
    backend = "dynamodb"

    def __init__(self, prefix: str, endpoint: str | None):
        import boto3  # 延遲匯入
        from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
        from botocore.config import Config
        kw = {"endpoint_url": endpoint} if endpoint else {}
        self._c = boto3.client("dynamodb", config=Config(retries={"max_attempts": 8, "mode": "adaptive"}), **kw)
        self._ser, self._des = TypeSerializer(), TypeDeserializer()
        self.t = {k: f"{prefix}{k}" for k in TABLES}

    def _item(self, d: dict) -> dict:
        return {k: self._ser.serialize(_to_dynamo(v)) for k, v in d.items() if v is not None}

    def _plain(self, item: dict) -> dict:
        return {k: _from_dynamo(self._des.deserialize(v)) for k, v in item.items()}

    def _val(self, v):
        return self._ser.serialize(_to_dynamo(v))

    # ------------------------------------------------------------ videos
    def create_video(self, item: dict) -> None:
        self._c.put_item(TableName=self.t["videos"], Item=self._item({**item, "feed": FEED_PK}),
                         ConditionExpression="attribute_not_exists(video_id)")

    def get_video(self, video_id: str) -> dict | None:
        r = self._c.get_item(TableName=self.t["videos"], Key={"video_id": {"S": video_id}}, ConsistentRead=True)
        return self._plain(r["Item"]) if "Item" in r else None

    def update_video(self, video_id: str, expect_status: list[str] | None = None, remove: list[str] | None = None,
                     **fields) -> dict:
        """SET fields；expect_status 有給 → 只有目前 status 在清單內才更新（狀態機的 compare-and-set）。"""
        names, values, sets = {}, {}, []
        for i, (k, v) in enumerate(fields.items()):
            names[f"#f{i}"], values[f":v{i}"] = k, self._val(v)
            sets.append(f"#f{i} = :v{i}")
        expr = "SET " + ", ".join(sets) if sets else ""
        if remove:
            for j, k in enumerate(remove):
                names[f"#r{j}"] = k
            expr += " REMOVE " + ", ".join(f"#r{j}" for j in range(len(remove)))
        kw = {}
        if expect_status:
            names["#st"] = "status"
            for j, s in enumerate(expect_status):
                values[f":e{j}"] = {"S": s}
            kw["ConditionExpression"] = "#st IN (" + ", ".join(f":e{j}" for j in range(len(expect_status))) + ")"
        if values:
            kw["ExpressionAttributeValues"] = values
        try:
            r = self._c.update_item(TableName=self.t["videos"], Key={"video_id": {"S": video_id}},
                                    UpdateExpression=expr.strip(), ExpressionAttributeNames=names,
                                    ReturnValues="ALL_NEW", **kw)
        except self._c.exceptions.ConditionalCheckFailedException as e:
            raise StatusConflict(video_id) from e
        return self._plain(r["Attributes"])

    def add_views(self, video_id: str, n: int) -> None:
        self._c.update_item(TableName=self.t["videos"], Key={"video_id": {"S": video_id}},
                            UpdateExpression="ADD #v :n", ConditionExpression="attribute_exists(video_id)",
                            ExpressionAttributeNames={"#v": "views"}, ExpressionAttributeValues={":n": {"N": str(n)}})

    def recent_videos(self, limit: int = 50) -> list[dict]:
        r = self._c.query(TableName=self.t["videos"], IndexName="by_created",
                          KeyConditionExpression="feed = :f", ExpressionAttributeValues={":f": {"S": FEED_PK}},
                          ScanIndexForward=False, Limit=limit)
        return [self._plain(i) for i in r.get("Items", [])]

    # ------------------------------------------------------------ parts（可續傳上傳）
    def put_part(self, video_id: str, part_number: int, etag: str, size: int) -> None:
        self._c.put_item(TableName=self.t["parts"], Item=self._item(
            {"video_id": video_id, "part_number": part_number, "etag": etag, "size": size, "verified_at": now_ms()}))

    def list_parts(self, video_id: str) -> dict[int, dict]:
        out, start = {}, None
        while True:
            kw = {"ExclusiveStartKey": start} if start else {}
            r = self._c.query(TableName=self.t["parts"], KeyConditionExpression="video_id = :v",
                              ExpressionAttributeValues={":v": {"S": video_id}}, ConsistentRead=True, **kw)
            for it in r.get("Items", []):
                p = self._plain(it)
                out[p["part_number"]] = p
            start = r.get("LastEvaluatedKey")
            if not start:
                return out

    # ------------------------------------------------------------ tasks（DAG 節點狀態）
    def put_task(self, video_id: str, task: str, **fields) -> None:
        names, values, sets = {}, {}, []
        for i, (k, v) in enumerate(fields.items()):
            names[f"#f{i}"], values[f":v{i}"] = k, self._val(v)
            sets.append(f"#f{i} = :v{i}")
        self._c.update_item(TableName=self.t["tasks"], Key={"video_id": {"S": video_id}, "task": {"S": task}},
                            UpdateExpression="SET " + ", ".join(sets), ExpressionAttributeNames=names,
                            ExpressionAttributeValues=values)

    def list_tasks(self, video_id: str) -> list[dict]:
        out, start = [], None
        while True:
            kw = {"ExclusiveStartKey": start} if start else {}
            r = self._c.query(TableName=self.t["tasks"], KeyConditionExpression="video_id = :v",
                              ExpressionAttributeValues={":v": {"S": video_id}}, **kw)
            out += [self._plain(i) for i in r.get("Items", [])]
            start = r.get("LastEvaluatedKey")
            if not start:
                return out

    # ------------------------------------------------------------ 刪除（demo 清理用：app/tools/prune.py）
    def delete_video(self, video_id: str) -> dict:
        """刪掉一支影片在三張表的所有列。回傳各表刪了幾列。"""
        out = {"videos": 0, "parts": 0, "tasks": 0}
        for table, sk, rows in (("parts", "part_number", list(self.list_parts(video_id).values())),
                                ("tasks", "task", self.list_tasks(video_id))):
            for i in range(0, len(rows), 25):
                req = [{"DeleteRequest": {"Key": {"video_id": {"S": video_id}, sk: self._val(r[sk])}}}
                       for r in rows[i:i + 25]]
                pending = {self.t[table]: req}
                while pending:
                    pending = self._c.batch_write_item(RequestItems=pending).get("UnprocessedItems") or {}
            out[table] = len(rows)
        self._c.delete_item(TableName=self.t["videos"], Key={"video_id": {"S": video_id}})
        out["videos"] = 1
        return out

    # ------------------------------------------------------------ schema（只在 DynamoDB Local；正式版由 Terraform 建）
    def ensure_tables(self) -> list[str]:
        if not DYNAMO_ENDPOINT:
            raise RuntimeError("ensure_tables 只允許在 DYNAMO_ENDPOINT（DynamoDB Local）下執行；正式版用 Terraform")
        existing = set(self._c.list_tables().get("TableNames", []))
        created = []
        for name, (pk, pkt, sk, skt) in TABLES.items():
            tn = self.t[name]
            if tn in existing:
                continue
            attrs = [{"AttributeName": pk, "AttributeType": pkt}]
            keys = [{"AttributeName": pk, "KeyType": "HASH"}]
            if sk:
                attrs.append({"AttributeName": sk, "AttributeType": skt})
                keys.append({"AttributeName": sk, "KeyType": "RANGE"})
            kw = {}
            if name == "videos":
                attrs += [{"AttributeName": "feed", "AttributeType": "S"},
                          {"AttributeName": "created_at", "AttributeType": "N"}]
                kw["GlobalSecondaryIndexes"] = [{
                    "IndexName": "by_created",
                    "KeySchema": [{"AttributeName": "feed", "KeyType": "HASH"},
                                  {"AttributeName": "created_at", "KeyType": "RANGE"}],
                    "Projection": {"ProjectionType": "ALL"}}]
            self._c.create_table(TableName=tn, AttributeDefinitions=attrs, KeySchema=keys,
                                 BillingMode="PAY_PER_REQUEST", **kw)
            created.append(tn)
        return created


store = DynamoStore(DYNAMO_TABLE_PREFIX, DYNAMO_ENDPOINT)
