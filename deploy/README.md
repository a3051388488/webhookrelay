# 部署到一台 VPS

目标：一个公网 HTTPS 地址，API + worker + Postgres 一套起，重启机器能自己回来。

全程约 20 分钟。**没有域名也可以先跑**（用 `localhost`，只能本机访问）。

---

## 0. 准备

一台 2C2G 的 VPS（阿里云/腾讯云/Vultr/Linode 都行），装好 Docker：

```bash
curl -fsSL https://get.docker.com | sh
```

有域名的话，先加一条 A 记录指向这台机器的 IP。Caddy 会自动申请证书。

---

## 1. 上传代码

```bash
git clone <你的仓库地址> webhook-relay
cd webhook-relay
```

没有仓库就本地打包再 `scp` 上去（**不要**带上 `.venv`、`.deps`、`*.db`）。

---

## 2. 配置

```bash
cp .env.production.example .env
```

然后填三个必填项：

```bash
# 生成数据库密码
python3 -c "import secrets; print(secrets.token_urlsafe(24))"

# 生成 API Key（建议一次生成两把，方便以后轮换）
python3 -c "import secrets; print('sk_' + secrets.token_urlsafe(32))"
```

编辑 `.env`：

| 变量 | 说明 |
|---|---|
| `POSTGRES_PASSWORD` | 上一步生成的密码 |
| `API_KEYS` | 两把 key 用逗号分隔 |
| `DOMAIN` | 你的域名；没有就填 `localhost` |

> `.env` 里有密码，**确认它在 `.gitignore` 里**。

---

## 3. 起服务

```bash
docker compose -f docker-compose.prod.yml up -d --build
```

启动顺序是编排好的：

```
db 就绪 → migrate（alembic upgrade head）→ api + worker
```

看进度：

```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs -f api
```

---

## 4. 验证

```bash
# 健康检查（应该返回 {"status":"ok"}）
curl -s https://你的域名/healthz

# 就绪检查（会真的查一次数据库）
curl -s https://你的域名/readyz

# 管理接口必须带 key，不带应该 401
curl -s -o /dev/null -w "%{http_code}\n" https://你的域名/api/sources
curl -s -H "X-API-Key: 你的key" https://你的域名/api/sources
```

`/docs` 在生产环境**故意关闭**了——想临时看，把 `ENVIRONMENT` 改成 development 重启，看完记得改回来。

---

## 5. 跑一遍真实链路

```bash
# 建接收端，记下 secret
curl -X POST https://你的域名/api/sources \
  -H "X-API-Key: 你的key" -H "Content-Type: application/json" \
  -d '{"slug":"demo"}'

# 配转发目标（指向你真实的下游）
curl -X POST https://你的域名/api/sources/demo/destinations \
  -H "X-API-Key: 你的key" -H "Content-Type: application/json" \
  -d '{"url":"https://你的下游地址/hook"}'

# 看统计
curl -H "X-API-Key: 你的key" https://你的域名/api/stats
```

---

## 6. 日常运维

```bash
# 看日志
docker compose -f docker-compose.prod.yml logs -f worker

# 重启 worker（会先做完手上的投递再退出）
docker compose -f docker-compose.prod.yml restart worker

# 更新代码后重建
git pull && docker compose -f docker-compose.prod.yml up -d --build

# 改表结构后跑迁移
docker compose -f docker-compose.prod.yml run --rm migrate

# 备份数据库
docker compose -f docker-compose.prod.yml exec db \
  pg_dump -U relay relay | gzip > backup-$(date +%F).sql.gz
```

**建议加一条 cron 每天备份**，并定期试恢复一次（没试过恢复的备份不算备份）。

---

## 7. 上线检查清单

- [ ] `ENVIRONMENT=production`（关 /docs）
- [ ] `API_KEYS` 已配置，且**不是**默认值
- [ ] `ALLOW_PRIVATE_DESTINATIONS` 未开启
- [ ] `AUTO_CREATE_SCHEMA=0`（建表只走 Alembic）
- [ ] Postgres 端口没有映射到宿主机
- [ ] `/readyz` 返回 200
- [ ] 用一个错 key 调 `/api/sources` 得到 401
- [ ] 数据库已配置每日备份
- [ ] 死信告警有去处（把 `LOG_JSON=1` 的 ERROR 日志接到告警平台）

---

## 还没做的（别假装它有）

这个项目是「能上线」的水平，不是「大规模生产」的水平。真要继续，按顺序补：

1. **限流是单进程的**：多副本时每个副本各算各的，要换成 Redis
2. **指标只有 /metrics**：没有 Prometheus + Grafana + 告警规则
3. **没有分布式追踪**：排查跨服务问题会慢
4. **secret 明文存在数据库**：见 README「已知简化」
5. **单机部署**：机器挂了就全挂，靠备份恢复
