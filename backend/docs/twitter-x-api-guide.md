# Twitter / X API 调用指南

> 整理时间：2026-04-25  
> 来源：官方文档 docs.x.com、Tweepy 官方文档、X Developers Forum

---

## 1. 后台入口

**Developer Portal**：https://developer.x.com/en/portal/projects-and-apps

在此处：
- 创建 Project 和 App
- 获取密钥（API Key / Secret、Access Token / Secret、Bearer Token）
- 设置 App 权限（Read / Write / Direct Messages）

---

## 2. 定价模式（2026 年现状）

X API 已从订阅制转为 **按用量付费（pay-per-use）**，先购买信用积分再按请求消耗。

| 操作 | 单价 |
|---|---|
| 读取帖文（Post） | $0.005 / 条 |
| 读取用户信息 | $0.010 / 条 |
| 读取自己账号数据（Owned Reads） | $0.001 / 条 |
| 创建纯文本帖文 | $0.015 / 次 |
| 创建带 URL 帖文 | $0.200 / 次 |

旧订阅层级（legacy）：Basic $100/月、Pro $5,000/月、Enterprise $42,000+/月。

免费层仍存在但极度受限，且已移除点赞/关注端点。

---

## 3. 认证方式

| 方式 | 用途 |
|---|---|
| **OAuth 1.0a**（4 个密钥） | 写操作（发推等），必须 |
| **Bearer Token**（App only） | 只读公开数据（搜索、读时间线） |
| **OAuth 2.0 + PKCE** | 新应用推荐，细粒度用户授权 |

**关键**：`POST /2/tweets`（发推）**不支持** Bearer Token，必须用 OAuth 1.0a。

---

## 4. 需要的密钥

在 Developer Portal → Keys and Tokens 页面获取：

```
consumer_key        = "API Key"
consumer_secret     = "API Key Secret"
access_token        = "Access Token"
access_token_secret = "Access Token Secret"
bearer_token        = "Bearer Token"（只读操作用）
```

> 修改 App 权限为 Read and Write 后，需**重新生成** Access Token 才生效。

---

## 5. Python 代码示例

### 安装

```bash
pip install tweepy
```

### 5.1 发推（OAuth 1.0a）

```python
import tweepy

client = tweepy.Client(
    consumer_key="",
    consumer_secret="",
    access_token="",
    access_token_secret=""
)

response = client.create_tweet(text="Hello from Tweepy!")
print(f"https://twitter.com/user/status/{response.data['id']}")
```

### 5.2 搜索推文（Bearer Token）

```python
import tweepy

client = tweepy.Client(bearer_token="")

response = client.search_recent_tweets("Python", max_results=10)
for tweet in response.data:
    print(tweet.id, tweet.text)
```

### 5.3 获取某用户的推文

```python
response = client.get_users_tweets(user_id=2244994945, max_results=100)
for tweet in response.data:
    print(tweet.text)
```

### 5.4 原生 requests（手动 OAuth 1.0a）

```bash
pip install requests-oauthlib
```

```python
import requests
from requests_oauthlib import OAuth1

auth = OAuth1(consumer_key, consumer_secret, access_token, access_token_secret)
response = requests.post(
    "https://api.twitter.com/2/tweets",
    auth=auth,
    json={"text": "Hello!"}
)
print(response.json())
```

---

## 6. API Base URL 与常用端点

Base URL：`https://api.twitter.com/2/`

| 功能 | 端点 |
|---|---|
| 发推 | `POST /2/tweets` |
| 搜索（近 7 天） | `GET /2/tweets/search/recent` |
| 用户推文列表 | `GET /2/users/{id}/tweets` |
| 用户信息 | `GET /2/users/{id}` |

---

## 7. 参考链接

- 官方定价：https://docs.x.com/x-api/getting-started/pricing
- 官方认证文档：https://docs.x.com/fundamentals/authentication/overview
- Tweepy 示例：https://docs.tweepy.org/en/stable/examples.html
- Tweepy GitHub 示例：https://github.com/tweepy/tweepy/blob/master/examples/API_v2/create_tweet.py
