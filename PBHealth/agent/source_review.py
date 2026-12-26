"""Summarize HealthKit attribution, never infer the sensor from a saving app."""
from collections import defaultdict
from html import escape
import json
from history_store import TYPES

NAMES=dict(body_mass="体重",workout="训练",walking_distance="步行及跑步距离",steps="步数",
    sleep="睡眠",mindful_minutes="正念",exercise_minutes="锻炼",active_energy="活动能量",
    dietary_energy="饮食能量",dietary_water="饮水",dietary_caffeine="咖啡因",heart_rate="心率",
    hrv_sdnn="心率变异性",resting_hr="静息心率",vo2_max="最大摄氧量",
    oxygen_saturation="血氧",respiratory_rate="呼吸频率")
ACTIVITIES={11:"交叉训练",13:"骑行",20:"功能性力量训练",24:"徒步",37:"跑步",50:"传统力量训练",52:"步行",46:"游泳",63:"高强度间歇训练",64:"跳绳",57:"瑜伽",59:"核心训练"}


def attributes(meta,activity):
    bundle=meta["source"]
    if bundle.startswith("com.apple.health."):
        writer="Apple 系统来源"
    elif bundle=="com.apple.Health": writer="Apple 健康"
    elif bundle=="com.apple.siri": writer="Siri"
    else: writer=meta.get("writer") or bundle or "未知"
    device=dict(AppleWatch="Apple Watch",iPhone="iPhone",Other="其他",Unknown="未知")[meta["device"]]
    name=NAMES[meta["kind"]]
    if meta["kind"]=="workout":
        where={True:"室内",False:"室外",None:"场地未注明 · "}[meta.get("indoor")]
        name=where+ACTIVITIES.get(activity,"其他训练")
    flag={True:"是",False:"否",None:"未注明"}[meta.get("manual")]
    sensor=" · ".join(v for v in (meta.get("manufacturer"),meta.get("model")) if v)
    if not sensor: sensor="未提供"
    return writer,name,device,sensor,flag


def source_view(db,home=None):
    context=""
    if home:
        notes=home/"history-notes.json"
        if not notes.is_symlink() and notes.is_file() and not notes.stat().st_mode & 0o077:
            try:
                owner=json.loads(notes.read_bytes()).get("deviceContext",{})
                if owner.get("evidence")=="confirmed_by_owner":
                    context="<p>本人回忆 · "+escape(owner["text"])+" 具体样本按下表核对。</p>"
            except (OSError,ValueError,TypeError,AttributeError,KeyError):
                pass
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='origins'").fetchone():
        return ""
    flags=dict(db.execute("SELECT kind,complete FROM provenance_progress"))
    total=sum(flags.values())
    catalog={i:json.loads(v) for i,v in db.execute("SELECT id,evidence FROM origins")}
    if not catalog: return ""
    partial=total<len(TYPES)
    query="""SELECT origin,activity,count(*),date(min(begin),'unixepoch','+8 hours'),
              date(max(begin),'unixepoch','+8 hours') FROM samples WHERE removed=0
              AND origin IS NOT NULL GROUP BY origin,activity"""
    groups=defaultdict(list)
    reviewed=0
    for i,t,n,start,end in db.execute(query):
        if i in catalog:
            meta=catalog[i]
            state="已核对" if flags.get(meta["kind"]) else "尚未读完"
            groups[(*attributes(meta,t),state)].append((n,start,end))
            reviewed+=n
    body=[]
    for k,values in sorted(groups.items(),key=lambda x:(x[0][1]!="体重",x[0])):
        count=sum(v[0] for v in values)
        dates=min(v[1] for v in values)+" 至 "+max(v[2] for v in values)
        body.append("<tr>"+"".join("<td>"+escape(x)+"</td>" for x in (*k,f"{count:,}",dates))+"</tr>")
    status="部分明细尚未读完" if partial else "已核对本轮可见记录"
    return f"""<details><summary>记录来源与测量设备 · {total} / {len(TYPES)} 类 · {reviewed:,} 条 · {status}</summary>
    {context}<p>写入应用和保存设备说明由谁存入。测量设备仅列健康记录提供的厂商和型号，手工录入标记缺失时保留未知。
    室内跑步不能确认具体跑步机。这里统计样本条数，同一活动可能由多个来源记录，不能直接相加。</p>
    <div class="scroll"><table><tr><th>写入应用</th><th>项目</th><th>保存设备</th><th>测量设备字段</th>
    <th>手工录入</th><th>本轮读取</th><th>条数</th><th>可见日期范围（北京）</th></tr>{''.join(body)}</table></div></details>"""
