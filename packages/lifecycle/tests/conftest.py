import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "support"))

from cloud_fixtures import cloud_settings as cloud_settings
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import evidence_bucket as evidence_bucket
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from rig_fixture import rig as rig
