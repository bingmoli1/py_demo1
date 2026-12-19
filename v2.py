import asyncio
import os
import re
import sys
import json
import sqlite3
import time

import psutil
from playwright.async_api import async_playwright
from urllib.parse import urlparse

URL_PATTERN = re.compile(
    r'https?://[^\s/$.?#].[^\s]*'
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0"
)

not_clean_arr = set()
num_add = 0
new_failures = set()
select = None
lock = None
PAGE_LIMIT = None

DB_PATH = None
DB_CONN = None
DB_PENDING = 0
INIT_PATH = None

# 抓取记录:每条源(init.json 里的一行)这一轮抓到了哪些订阅链接、
# 实际写进 v2rayN 的别名是什么。给 node_editor 的「查看」按钮用。
RECORD_NAME = 'sub_records.json'
RUN_RECORD = {}

# v2rayN 订阅的 sort(排序)值 = 别名 * 100。
# 别名就是备注里写的序号,所以序号 3 的订阅 sort = 300。
# 每条源之间空出 100 的间隔,以后想手动插一条也用不着重排。
SORT_STEP = 100

# v2rayN 的 SubItem.SubItemType 枚举(ESubItemType):
# 1 = Group(分组), 2 = Subscription(订阅)。
# 手动在 v2rayN 里添加的订阅(别名「好」那条)就是这个类型,
# 不写的话库里是 NULL,编辑窗口的「类型」对不上,
# 更新全部订阅时也会被 IsSubscription() 过滤掉。
SUB_ITEM_TYPE_SUBSCRIPTION = 2


def db_commit(force=False):
    """批量提交:攒够 10 条或强制时才 commit"""
    global DB_PENDING

    if DB_CONN is None:
        return

    if DB_PENDING >= 10 or (force and DB_PENDING):
        try:
            DB_CONN.commit()
        except sqlite3.Error:
            pass
        DB_PENDING = 0


def add_error_count(cfg):
    """没抓到订阅链接时,给配置对象叠加错误次数"""
    if cfg is None:
        return

    # 抓取记录里标注这一轮失败(有历史结果的,记录文件里会沿用上次)
    record_failure(cfg.get('url'), '本轮没有抓到订阅链接')

    # 本轮刚由成功转为失败的条目单独记下来:
    # 收尾时跳过清库,否则上一轮抓到的订阅会被一并删掉
    if cfg.get('err', 0) == 0:
        new_failures.add(cfg.get('id', cfg.get('url')))

    cfg['err'] = cfg.get('err', 0) + 1

    print(
        f"错误次数 +1 -> {cfg['err']}  {cfg.get('url')}"
    )


def reset_error_count(cfg):
    """成功抓到订阅链接时,错误次数归零"""
    if cfg is None:
        return

    if cfg.get('err'):
        cfg['err'] = 0
        print(
            f"成功,错误次数归零  {cfg.get('url')}"
        )


def save_init_json():
    """运行结束后把错误次数写回 init.json"""
    if not INIT_PATH or select is None:
        return

    # id 每次运行都会重新分配,不用写回文件
    for v in select.get('select', []):
        v.pop('id', None)

    try:
        with open(
            INIT_PATH, 'w', encoding='utf-8'
        ) as f:
            json.dump(
                select, f,
                ensure_ascii=False, indent=4
            )
        print('已保存错误次数到 init.json')
    except OSError as e:
        print(f'保存 init.json 失败: {e}')


def get_running_v2rayn_path():
    for proc in psutil.process_iter(['name', 'exe']):
        try:
            if proc.info['name'] and proc.info['name'] == 'v2rayN.exe':
                exe_path = proc.info['exe']
                return os.path.dirname(exe_path)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return None


def saved_db_path():
    """上次运行记在 sub_records.json 里的 guiNDB.db 路径。

    v2rayN 没开时用它兜底: v2.py 可以退出 v2rayN 后再跑
    (改工作流默认开关必须趁 v2rayN 没运行, 否则会被它退出时覆盖)。
    """
    if INIT_PATH:
        base = os.path.dirname(INIT_PATH)
    else:
        base = os.path.dirname(os.path.abspath(sys.argv[0]))

    path = os.path.join(base, RECORD_NAME)

    try:
        with open(path, 'r', encoding='utf-8') as f:
            db = json.load(f).get('db') or ''
    except (OSError, ValueError, AttributeError):
        return None

    if db and os.path.isfile(db):
        return db

    return None


def get_db_path():
    """
    返回 guiNDB.db 路径。

    v2rayN 在运行就扫进程拿路径并缓存;没在运行则退回上次记录里
    的路径(文件还在就用), 这样关掉 v2rayN 也能先跑 v2.py。
    """
    global DB_PATH

    if DB_PATH and os.path.isfile(DB_PATH):
        return DB_PATH

    command = get_running_v2rayn_path()

    if command:
        path = os.path.join(
            command,
            'guiConfigs',
            'guiNDB.db'
        )
        if os.path.isfile(path):
            DB_PATH = path
            return DB_PATH

    path = saved_db_path()

    if path:
        DB_PATH = path
        return DB_PATH

    return None


def workflow_sub_ids(db_path):
    """库里所有启用中的订阅 Id(工作流面板只列 Enabled 且 Subscription 的)。"""
    try:
        con = sqlite3.connect(db_path)
    except sqlite3.Error:
        return []

    try:
        rows = con.execute(
            'SELECT Id FROM SubItem '
            'WHERE SubItemType = ? AND Enabled = 1 '
            'ORDER BY CAST(Sort AS INTEGER) DESC, Id',
            (SUB_ITEM_TYPE_SUBSCRIPTION,)
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()

    return [str(r[0]) for r in rows if r and r[0]]


def sync_workflow_sub_ids(db_path):
    """
    把库里所有订阅 Id 写进 v2rayN「订阅更新工作流」的开关名单
    (guiNConfig.json -> SubscriptionWorkflowItem.SubIds), 让这些订阅
    在工作流面板里默认打开。

    只能在 v2rayN 没运行时改: v2rayN 把配置缓存在内存里, 退出时会
    用内存里的旧名单整份覆盖 guiNConfig.json, 开着改会被写回去。
    """
    if not db_path:
        return

    if get_running_v2rayn_path():
        print(
            'v2rayN 正在运行,跳过更新工作流默认打开名单'
            '(它是内存缓存,退出时会覆盖配置文件;'
            '退出 v2rayN 后再跑一次 v2.exe 即可)'
        )
        return

    cfg_path = os.path.join(
        os.path.dirname(db_path), 'guiNConfig.json'
    )

    if not os.path.isfile(cfg_path):
        print(f'未找到 {cfg_path},跳过工作流默认打开')
        return

    ids = workflow_sub_ids(db_path)

    if not ids:
        return

    try:
        with open(cfg_path, 'rb') as f:
            raw = f.read()
        crlf = b'\r\n' in raw
        cfg = json.loads(raw.decode('utf-8-sig'))
        if not isinstance(cfg, dict):
            return

        wf = cfg.get('SubscriptionWorkflowItem')
        if not isinstance(wf, dict):
            wf = {}
            cfg['SubscriptionWorkflowItem'] = wf

        if wf.get('SubIds') == ids:
            return

        wf['SubIds'] = ids

        text = json.dumps(cfg, ensure_ascii=False, indent=2)
        if crlf:
            text = text.replace('\n', '\r\n')

        tmp = cfg_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        os.replace(tmp, cfg_path)
        print(f'已把 {len(ids)} 条订阅设为工作流默认打开')
    except (OSError, ValueError, UnicodeDecodeError) as e:
        print(f'更新工作流默认打开名单失败: {e}')


def close_db_conn():
    global DB_CONN

    db_commit(force=True)

    try:
        if DB_CONN is not None:
            DB_CONN.close()
    except sqlite3.Error:
        pass

    DB_CONN = None


def is_valid_url(url):
    """校验链接格式,非法返回 False"""
    if not url or not isinstance(url, str):
        return False

    url = url.strip()
    if not url:
        return False

    if not url.startswith(('http://', 'https://')):
        return False

    if not URL_PATTERN.fullmatch(url):
        return False

    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    if parsed.scheme not in ('http', 'https'):
        return False
    if not parsed.netloc:
        return False
    if not parsed.hostname:
        return False

    return True


def is_manual_remarks(remarks):
    """
    备注里有非 ASCII 字符(比如汉字)就当成用户手动改的名字。

    这类订阅:清理时不删、覆盖时也保住原来的名字。
    """
    if not remarks:
        return False

    return any(ord(ch) > 127 for ch in str(remarks))


def record_key(url):
    """源链接当记录用的键:去掉首尾空白"""
    return (url or '').strip()


def source_record(url, id_=None):
    """
    取(没有就新建)一条源的本轮记录。

    结构: {id, url, ok, error, items}

    items 里存的是这次真正写进 v2rayN 的订阅:
    {num, alias, url, sort, convertTarget, manual}
    """
    key = record_key(url)

    if not key:
        return None

    rec = RUN_RECORD.get(key)

    if rec is None:
        rec = {
            'id': id_,
            'url': url,
            'ok': False,
            'error': '',
            'items': []
        }
        RUN_RECORD[key] = rec
    elif id_ is not None and not rec.get('id'):
        rec['id'] = id_

    return rec


def record_sub_item(
    src_url,
    num,
    alias,
    url,
    convert_target,
    sort_value
):
    """
    记一条写入成功的订阅。

    alias 是实际写进 remarks 的值:默认是序号,库里原来是汉字(手动订阅)
    时记的就是那个汉字 —— 这才是「保存时的别名」。
    """
    rec = source_record(src_url)

    if rec is None:
        return

    rec['items'].append({
        'num': num,
        'alias': str(alias),
        'url': url,
        'sort': sort_value,
        'convertTarget': convert_target or '',
        'manual': str(alias) != str(num)
    })

    rec['ok'] = True
    rec['error'] = ''


def record_failure(src_url, error='抓取失败'):
    """本轮没写进任何订阅(没抓到 / 链接非法 / v2rayN 没开)"""
    rec = source_record(src_url)

    if rec is None:
        return

    # 已经写进去一部分的不算失败,别把成功记录抹掉
    if rec['items']:
        return

    rec['ok'] = False

    if not rec['error']:
        rec['error'] = error


def save_run_record():
    """
    把本轮结果写到 init.json 旁边的 sub_records.json。

    本轮失败的源沿用上次成功的结果(标注失败原因),这样「查看」里
    至少还能看到上次抓到的链接,不至于空白。
    """
    if not INIT_PATH or select is None:
        return

    path = os.path.join(
        os.path.dirname(INIT_PATH), RECORD_NAME
    )

    old_sources = {}

    try:
        with open(path, 'r', encoding='utf-8') as f:
            old = json.load(f)

        for s in old.get('sources', []):
            if isinstance(s, dict) and s.get('url'):
                old_sources[record_key(s['url'])] = s
    except (OSError, ValueError):
        old_sources = {}

    now = time.strftime('%Y-%m-%d %H:%M:%S')
    sources = []

    for idx, cfg in enumerate(
        select.get('select', []), 1
    ):
        url = cfg.get('url') or ''
        key = record_key(url)
        rec = RUN_RECORD.get(key)
        prev = old_sources.get(key) or {}

        if cfg.get('sel_all'):
            mode = 'sel_all'
        elif cfg.get('sel'):
            mode = 'sel'
        else:
            mode = 'direct'

        items = (rec or {}).get('items') or []

        # 并发写进来的顺序是乱的,按编号排一下再看
        items = sorted(
            items,
            key=lambda x: x.get('num') or 0
        )

        entry = {
            'id': idx,
            'url': url,
            'mode': mode,
            'time': now,
            'ok': bool(rec and rec['ok']),
            'error': (rec or {}).get('error') or ''
        }

        if (rec or {}).get('items'):
            entry['items'] = items
            entry['items_time'] = now
        else:
            entry['items'] = prev.get('items') or []
            entry['items_time'] = prev.get('items_time') or ''

        sources.append(entry)

    data = {
        'time': now,
        'db': DB_PATH or '',
        'total': sum(len(s['items']) for s in sources),
        'sources': sources
    }

    tmp = path + '.tmp'

    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        print(
            f'已保存抓取记录({data["total"]} 条订阅) '
            f'到 {RECORD_NAME}'
        )
    except OSError as e:
        print(f'保存抓取记录失败: {e}')


def up_sub_item(url, remarks, id_, convert_target, src_url=None):
    # src_url 是 init.json 里这一行的源链接;直接订阅时它等于 url
    src_url = src_url or url

    if not is_valid_url(url):
        print(f"跳过非法链接: {url}")
        record_failure(src_url, '订阅链接格式非法,没有写入')
        return

    if id_ not in not_clean_arr:
        not_clean_arr.add(id_)

    db_path = get_db_path()

    if not db_path:
        print('v2rayN 未运行')
        record_failure(src_url, 'v2rayN 未运行,没有写入')
        return

    # 和 v2rayN 手动添加订阅时保存的字段保持一致:
    # 类型 = Subscription(2),Enabled = 1(否则更新订阅会跳过)
    sql = '''
        INSERT OR REPLACE INTO SubItem
        (remarks, url, id, convertTarget, sort, SubItemType, Enabled)
        VALUES (?, ?, ?, ?, ?, ?, 1)
    '''
    # 备注(别名)默认写序号;sort 按序号 * 100 写
    sub_remarks = str(id_)
    sub_sort = int(sub_remarks) * SORT_STEP

    # 连接全程复用;失败时重开一次再试
    for attempt in (1, 2):
        try:
            global DB_CONN

            if DB_CONN is None:
                DB_CONN = sqlite3.connect(db_path)
                # v2rayN 同时在读库:等锁而不是立刻报错
                DB_CONN.execute(
                    'PRAGMA busy_timeout = 5000'
                )
                # 牺牲一点崩溃安全性换速度
                DB_CONN.execute(
                    'PRAGMA synchronous = NORMAL'
                )

            # 该 id 上已经是用户手动改的汉字名字时,别用序号盖掉它
            keep_remarks = sub_remarks

            row = DB_CONN.execute(
                'SELECT remarks FROM SubItem WHERE id = ?',
                (str(id_),)
            ).fetchone()

            if row and is_manual_remarks(row[0]):
                keep_remarks = row[0]

            DB_CONN.execute(
                sql,
                (
                    keep_remarks,
                    url,
                    str(id_),
                    convert_target,
                    sub_sort,
                    SUB_ITEM_TYPE_SUBSCRIPTION
                )
            )

            # 记下这条源这次写进去的订阅(编号 + 别名 + 链接)
            record_sub_item(
                src_url,
                id_,
                keep_remarks,
                url,
                convert_target,
                sub_sort
            )

            global DB_PENDING
            DB_PENDING += 1
            db_commit()
            return
        except sqlite3.Error as e:
            print(f"数据库错误: {e}")
            close_db_conn()

    # 两次都没写进去
    record_failure(src_url, '数据库写入失败,没有写入')


def cleanup_database(num_list):
    db_path = get_db_path()

    if not db_path:
        print('v2rayN 未运行')
        return

    if not num_list:
        print('未提供保留的记录列表，删除了 0 条记录')
        return

    # 用订阅 id 判断"本轮写过谁",不要用 sort:
    # sort 是 序号 * 100,这一轮没抓成功的条目库里还是旧格式的
    # sort(等于序号),拿 sort 去比会把它们误判成垃圾删掉。
    keep_ids = set(str(int(n)) for n in num_list)

    global DB_CONN

    try:
        if DB_CONN is None:
            DB_CONN = sqlite3.connect(db_path)
            DB_CONN.execute(
                'PRAGMA busy_timeout = 5000'
            )
            DB_CONN.execute(
                'PRAGMA synchronous = NORMAL'
            )

        # 先把攒着的插入提交掉,再执行清理
        db_commit(force=True)

        rows = DB_CONN.execute(
            'SELECT rowid, id, remarks FROM SubItem'
        ).fetchall()

        manual_kept = []
        to_delete = []

        for rowid, sub_id, remarks in rows:
            # 本轮抓到的订阅,留着(不管它 sort 是多少)
            if str(sub_id) in keep_ids:
                continue

            # 汉字别名 = 用户自己在 v2rayN 里加的,一条都不许删
            if is_manual_remarks(remarks):
                manual_kept.append(str(remarks))
                continue

            to_delete.append(rowid)

        if manual_kept:
            show = '、'.join(manual_kept[:5])

            if len(manual_kept) > 5:
                show += f' 等 {len(manual_kept)} 条'

            print(f'跳过手动添加的订阅(汉字别名): {show}')

        if not to_delete:
            print(
                f'没有需要清理的记录（保留 '
                f'{len(keep_ids)} 条）'
            )
            return

        deleted = 0

        # 分批删,别把 SQLite 的参数个数顶爆
        for start in range(0, len(to_delete), 500):
            chunk = to_delete[start:start + 500]
            ph = ', '.join('?' for _ in chunk)

            cursor = DB_CONN.execute(
                f'DELETE FROM SubItem '
                f'WHERE rowid IN ({ph})',
                chunk
            )
            deleted += cursor.rowcount

        DB_CONN.commit()

        print(
            f'删除了不在 {num_list} 中的记录，'
            f'共 {deleted} 条'
        )
    except sqlite3.Error as e:
        print(f'删除错误: {e}')


def find_init_json():
    """
    先找当前工作目录,再找 exe/脚本所在目录,
    双击 exe 运行时不受"打开方式"影响。
    """
    paths = [
        os.path.join(os.getcwd(), 'init.json')
    ]

    if getattr(sys, 'frozen', False):
        paths.append(os.path.join(
            os.path.dirname(os.path.abspath(sys.executable)),
            'init.json'
        ))

    paths.append(os.path.join(
        os.path.dirname(os.path.abspath(sys.argv[0])),
        'init.json'
    ))

    for p in paths:
        if os.path.isfile(p):
            return p

    return None


class SubGet:

    def __init__(self, browser):
        self.browser = browser
        self.context = None

    async def make_context(self):
        """
        同一任务共享一个上下文(保留 Cookie)。

        忽略证书错误;拦截图片/字体/媒体请求,
        只抓 DOM 文本,这些资源不需要。
        """
        self.context = await self.browser.new_context(
            user_agent=USER_AGENT,
            ignore_https_errors=True
        )

        async def block_heavy(route):
            if route.request.resource_type in (
                'image', 'font', 'media',
                'stylesheet', 'eventsource',
                'websocket', 'manifest'
            ):
                await route.abort()
            else:
                await route.continue_()

        await self.context.route('**/*', block_heavy)

    async def goto_with_retry(
        self,
        page,
        url,
        attempts=3,
        timeout=15000
    ):
        last_err = None

        for attempt in range(1, attempts + 1):
            try:
                await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=timeout
                )
                return
            except Exception as e:
                last_err = e
                print(
                    f"加载失败({attempt}/{attempts}): {url}"
                )
                await asyncio.sleep(1)

        raise last_err

    async def scrape_level(self, page, selectors):
        """
        递归处理 sel_all,同层多个链接并发抓取。

        例如:

        [
            ".btn-default",
            "input"
        ]

        执行过程:

        当前页面
            ↓
        找 .btn-default(并发进入所有 href)
            ↓
        找 input
            ↓
        获取 value / textContent
            ↓
        提取 URL
        """

        if not selectors:
            return []

        el = selectors[0]

        await page.wait_for_selector(
            el,
            state="attached",
            timeout=15000
        )

        # 如果已经是最后一层
        if len(selectors) == 1:

            contents = await page.eval_on_selector_all(
                el,
                """
                els => els.map(e =>
                    e.value ||
                    e.textContent ||
                    e.href ||
                    ''
                )
                """
            )

            match_urls = []

            for content in contents:
                if not content:
                    continue

                match = URL_PATTERN.search(content)

                if match:
                    match_urls.append(
                        match.group(0)
                    )

            return match_urls

        # 还有下一层:先收齐本层 href
        elements = await page.query_selector_all(el)

        hrefs = []

        for element in elements:
            href = await element.get_attribute(
                'href'
            )

            if not href:
                continue

            full_href = await page.evaluate(
                '(href) => new URL(href, location.href).href',
                href
            )

            hrefs.append(full_href)

        # 同层并发,总数受 PAGE_LIMIT 限制
        async def child(full_href):
            async with PAGE_LIMIT:
                new_page = await self.context.new_page()
                try:
                    print(
                        f"进入页面: {full_href}"
                    )
                    await self.goto_with_retry(
                        new_page,
                        full_href
                    )
                    return await self.scrape_level(
                        new_page,
                        selectors[1:]
                    )
                except Exception as e:
                    print(
                        f"处理 {full_href} 失败: {e}"
                    )
                    return []
                finally:
                    await new_page.close()

        results = await asyncio.gather(
            *(child(h) for h in hrefs)
        )

        all_match_urls = []

        for sub in results:
            all_match_urls.extend(sub)

        return all_match_urls

    async def initialize(
        self,
        url,
        selectors,
        id_,
        all_levels=False,
        cfg=None
    ):

        global not_clean_arr
        global num_add
        global select
        global lock

        if id_ not in not_clean_arr:
            not_clean_arr.add(id_)

        # 没有选择器
        if selectors is None:

            convert_target = (
                "mixed"
                if url.endswith(('.yaml', '.yml'))
                else ""
            )

            print(
                f"{id_} - {url}"
            )

            up_sub_item(
                url,
                url,
                id_,
                convert_target,
                src_url=url
            )

            return

        await self.make_context()

        page = await self.context.new_page()

        try:

            await self.goto_with_retry(
                page,
                url
            )

            # 首页可能被分流到落地页或加载不全。先确认第一层
            # 选择器真的出现,否则重新加载;避免一次抖动就让
            # 整条 sel_all 任务直接判失败。
            if all_levels and selectors:
                first_el = selectors[0]
                for attempt in range(1, 4):
                    try:
                        await page.wait_for_selector(
                            first_el,
                            state="attached",
                            timeout=8000
                        )
                        break
                    except Exception:
                        if attempt == 3:
                            print(
                                f"首页始终未出现 {first_el}: {url}"
                            )
                            raise
                        print(
                            f"首页未出现 {first_el}，"
                            f"重新加载({attempt}/3): {url}"
                        )
                        await self.goto_with_retry(
                            page,
                            url
                        )

            # ==================================================
            # sel_all 模式:递归抓取,所有 URL 都保存
            # ==================================================

            if all_levels:

                match_urls = await self.scrape_level(
                    page,
                    selectors
                )

                base = (
                    len(select['select'])
                    if select and 'select' in select
                    else 0
                )

                first = True

                for match_url in match_urls:

                    convert_target = (
                        "mixed"
                        if match_url.endswith(
                            ('.yaml', '.yml')
                        )
                        else ""
                    )

                    if first:
                        num = id_
                        first = False
                    else:
                        async with lock:
                            num_add += 1
                            num = base + num_add

                    print(
                        f"{id_} - {num}  {match_url}"
                    )

                    up_sub_item(
                        match_url,
                        match_url,
                        num,
                        convert_target,
                        src_url=url
                    )

                if not match_urls:
                    print(
                        f"失败：{url}"
                    )
                    add_error_count(cfg)
                else:
                    reset_error_count(cfg)

            # ==================================================
            # 普通 sel 模式:取所有匹配元素,每个元素各保存 1 条链接
            # ==================================================

            else:

                if (
                    isinstance(selectors, list)
                    and selectors
                ):
                    if len(selectors) > 1:
                        list_el = selectors[0]
                        el = selectors[1]
                    else:
                        list_el = None
                        el = selectors[0]
                else:
                    list_el = None
                    el = (
                        selectors
                        if selectors
                        else None
                    )

                if list_el:
                    try:
                        await page.wait_for_selector(
                            list_el,
                            state="attached",
                            timeout=15000
                        )

                        element = await page.query_selector(
                            list_el
                        )

                        if element:
                            href = await element.get_attribute(
                                'href'
                            )

                            if href:
                                full_href = await page.evaluate(
                                    '(href) => new URL(href, location.href).href',
                                    href
                                )

                                await self.goto_with_retry(
                                    page,
                                    full_href
                                )
                            else:
                                print(
                                    f"选择器 {list_el} 未找到 href 属性"
                                )
                        else:
                            print(
                                f"选择器 {list_el} 未找到元素"
                            )
                    except Exception as e:
                        print(
                            f"处理 {list_el} 时出错: {e}"
                        )

                if el:
                    await page.wait_for_selector(
                        el,
                        state="attached",
                        timeout=15000
                    )

                    contents = await page.eval_on_selector_all(
                        el,
                        """
                        els => els.map(e =>
                            e.textContent ||
                            e.value ||
                            ''
                        )
                        """
                    )

                    for i, content in enumerate(contents):

                        if not content:
                            continue

                        match = URL_PATTERN.search(
                            content
                        )

                        if match:
                            match_url = match.group(0)

                            convert_target = (
                                "mixed"
                                if match_url.endswith(
                                    ('.yaml', '.yml')
                                )
                                else ""
                            )

                            num = id_

                            if i > 0:
                                async with lock:
                                    num_add += 1
                                    base = (
                                        len(select['select'])
                                        if select
                                        and 'select' in select
                                        else 0
                                    )
                                    num = base + num_add

                            print(
                                f"{id_} - {num}  {match_url}"
                            )

                            reset_error_count(cfg)

                            return up_sub_item(
                                match_url,
                                match_url,
                                num,
                                convert_target,
                                src_url=url
                            )

                    print(
                        f"失败：{url}"
                    )

                    add_error_count(cfg)

        finally:
            await page.close()
            await self.context.close()


async def main():

    global select
    global lock
    global PAGE_LIMIT
    global INIT_PATH

    executable = (
        "C:\\Program Files (x86)\\Microsoft\\Edge"
        "\\Application\\msedge.exe"
    )

    async with async_playwright() as p:

        browser = await p.chromium.launch(

            headless=True,

            executable_path=executable,

            args=[

                "--disable-gpu",

                "--disable-software-rasterizer",

                "--disable-dev-shm-usage",

                "--disable-extensions",

                "--disable-background-networking",

                "--disable-default-apps",

                "--no-sandbox",

                "--no-first-run",

                "--no-default-browser-check",

                "--disable-sync",

                "--disable-translate",

                "--disable-background-timer-throttling",

                "--disable-renderer-backgrounding",

                "--disable-features=TranslateUI",

                "--blink-settings=imagesEnabled=false",

                "--mute-audio",
            ]
        )

        try:

            # ==========================================
            # 检查 init.json
            # ==========================================

            init_path = find_init_json()

            if not init_path:

                print(
                    '未找到 init.json 文件'
                )

                return

            INIT_PATH = init_path

            # ==========================================
            # 读取配置
            # ==========================================

            with open(
                init_path,
                'r',
                encoding='utf-8'
            ) as f:

                select = json.load(f)

            # ==========================================
            # 设置 ID
            # ==========================================

            for i, v in enumerate(
                select['select']
            ):

                v['id'] = i + 1

            # ==========================================
            # 并发控制
            # ==========================================

            sem = asyncio.Semaphore(8)

            lock = asyncio.Lock()

            # sel_all 会对同一个站点一次性开出几十个子页面,
            # 并发过高时集体撞上 15s 超时,压低到 6 留出余量
            PAGE_LIMIT = asyncio.Semaphore(6)

            # ==========================================
            # 单个任务
            # ==========================================

            async def task(v, i):

                async with sem:

                    try:

                        if v.get('sel_all'):

                            await SubGet(
                                browser
                            ).initialize(
                                v['url'],
                                v.get('sel_all'),
                                i + 1,
                                all_levels=True,
                                cfg=v
                            )

                        else:

                            await SubGet(
                                browser
                            ).initialize(
                                v['url'],
                                v.get('sel'),
                                i + 1,
                                cfg=v
                            )

                    except Exception as e:

                        print(
                            f"任务 {i + 1} 失败："
                            f"{v['url']}，错误：{e}"
                        )

                        add_error_count(v)

            # ==========================================
            # 创建任务
            # ==========================================

            tasks = [
                task(v, i)
                for i, v in enumerate(
                    select['select']
                )
            ]

            # ==========================================
            # 等待全部任务完成
            # ==========================================

            await asyncio.gather(
                *tasks, return_exceptions=True
            )

            # ==========================================
            # 清理数据库
            # ==========================================

            # 本轮有条目刚由成功转为失败时跳过清理:
            # 否则上一轮抓到、这一轮没抓到的订阅会被全部删掉
            # (sel_all 一次能写几十条,删起来最明显)
            if new_failures:
                print(
                    f"本轮 {len(new_failures)} 条由成功转为失败，"
                    "跳过清理以免误删已有订阅"
                )
            else:
                cleanup_database(
                    sorted(not_clean_arr)
                )

        finally:

            # 无论成功还是中途异常,都把错误次数落盘
            save_init_json()

            # 先提交并关掉库连接,再记抓取记录(免得记了实际没落库)
            close_db_conn()

            # 把库里的订阅设为「订阅更新工作流」默认打开
            # (v2rayN 开着时会被它内存里的旧名单覆盖, 函数里会跳过并提示)
            try:
                sync_workflow_sub_ids(DB_PATH or get_db_path())
            except Exception as e:
                print(f'更新工作流默认打开名单失败: {e}')

            # 抓取记录也给 node_editor 的「查看」留着
            save_run_record()

            await browser.close()


if __name__ == '__main__':

    try:
        asyncio.run(main())
    finally:
        # 运行结束后控制台窗口停留 10 秒再关闭,方便看日志
        print('10 秒后关闭窗口', flush=True)
        time.sleep(10)