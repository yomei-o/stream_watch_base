"""oauth_state / oauth_token（C++ 版は cpp/models/oauth.ddl から作った model_oauth.h）

日時は UTC の "YYYY-MM-DD HH:MM:SS" 文字列で持つ（SQLite でも MySQL でも C++ と同じ形になるように）。
"""
from sqlalchemy import Column, Integer, Text

from database import Base


class OauthState(Base):
    __tablename__ = "oauth_state"
    id = Column(Integer, primary_key=True, autoincrement=True)
    state = Column(Text, nullable=False)
    ret = Column(Text)
    ticket = Column(Text)
    skey = Column(Text)
    user = Column(Text)
    expire = Column(Text, nullable=False)


class OauthToken(Base):
    __tablename__ = "oauth_token"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user = Column(Text, nullable=False)
    provider = Column(Text, nullable=False)
    access_token = Column(Text, nullable=False)
    refresh_token = Column(Text)
    expire = Column(Text, nullable=False)
    updated_at = Column(Text, nullable=False)
