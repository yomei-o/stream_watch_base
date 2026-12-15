"""watch_project（C++ 版は cpp/models/watch.ddl から作った model_watch.h）

日時は UTC の "YYYY-MM-DD HH:MM:SS" 文字列で持つ（SQLite でも MySQL でも C++ と同じ形になるように）。
"""
from sqlalchemy import Column, Integer, Text

from database import Base


class WatchProject(Base):
    __tablename__ = "watch_project"
    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Text, nullable=False)
    company = Column(Text, nullable=False)
    name = Column(Text, nullable=False)
    type = Column(Text, nullable=False)       # spec/watchers.json の watchers のキー
    user = Column(Text, nullable=False)       # 作った人
    status = Column(Text, nullable=False)     # active | deleted
    desired = Column(Integer, nullable=False)  # 1 = 動かしておく、0 = 止めておく
    task = Column(Text)                       # 最後に立てたもの: ECS のタスク ARN か、ローカルの pid
    event = Column(Text)                      # 最後の出来事（画面に出す）
    event_time = Column(Text)
    created_at = Column(Text, nullable=False)
    updated_at = Column(Text, nullable=False)
