import sqlite3
conn = sqlite3.connect('data/yafip.db')
conn.row_factory = sqlite3.Row
cur = conn.cursor()

# 查询任务详情
task_id = '0e7249f180dd4a18826fb1333805bae4'
cur.execute('''
    SELECT id, task_type, executor, status, error_message, created_at, started_at, completed_at, params
    FROM task
    WHERE id = ?
''', (task_id,))
task = cur.fetchone()
if task:
    print('=== 任务信息 ===')
    for k in task.keys():
        v = task[k]
        if k == 'params':
            v = v[:500] if v else None
        if k == 'error_message':
            v = v[:1000] if v else None
        print(f'{k}: {v}')
else:
    print('未找到任务')

# 查询 task_log
print()
print('=== task_log ===')
cur.execute('''
    SELECT id, level, message, created_at
    FROM task_log
    WHERE task_id = ?
    ORDER BY created_at ASC
    LIMIT 50
''', (task_id,))
logs = cur.fetchall()
for l in logs:
    print(f'  [{l["level"]}] {l["created_at"]}: {l["message"][:300]}')

# 查询 staging 记录
print()
print('=== 关联 staging 记录 ===')
cur.execute('''
    SELECT id, dataset, status, symbol, error_message, created_at, validated_at, applied_at
    FROM staging_batch
    WHERE task_id = ?
    ORDER BY created_at DESC
    LIMIT 10
''', (task_id,))
staging = cur.fetchall()
for s in staging:
    print(f'  id={s["id"]}, dataset={s["dataset"]}, status={s["status"]}, symbol={s["symbol"]}')
    if s['error_message']:
        print(f'    error: {s["error_message"][:200]}')
conn.close()
