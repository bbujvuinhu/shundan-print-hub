"""中国行政区划（34 省级 + 330+ 地级市/自治州/地区/盟 + 高频电商县级市）反查与安全省市提取模块。

严格零 PII 设计：
- 仅用于提取安全的 (省份, 城市) 二元组与判定地址行政区特征；
- 绝不留存、返回或记录任何收件人姓名、手机号、街道、小区、楼栋或门牌信息；
- 避免将含省名/地名的商品名称（如「新疆长绒棉四件套大号」「重庆老街火锅底料」「云南白药牙膏」「广东风味腊肠小号」）误判为地址。
"""

from __future__ import annotations

import re
from typing import Sequence

# ---------------------------------------------------------------------------
# 1. 省级行政区规范映射（34 个省级单位）
# ---------------------------------------------------------------------------
MUNICIPALITIES: tuple[str, ...] = ("北京市", "上海市", "天津市", "重庆市")
MUNICIPALITY_SHORT: dict[str, str] = {
    "北京": "北京市",
    "上海": "上海市",
    "天津": "天津市",
    "重庆": "重庆市",
}
SPECIAL_REGIONS: tuple[tuple[str, str], ...] = (
    ("香港特别行政区", "香港特别行政区"),
    ("澳门特别行政区", "澳门特别行政区"),
    ("香港", "香港特别行政区"),
    ("澳门", "澳门特别行政区"),
)
AUTONOMOUS_REGIONS: tuple[tuple[str, str], ...] = (
    ("广西壮族自治区", "广西壮族自治区"),
    ("内蒙古自治区", "内蒙古自治区"),
    ("新疆维吾尔自治区", "新疆维吾尔自治区"),
    ("宁夏回族自治区", "宁夏回族自治区"),
    ("西藏自治区", "西藏自治区"),
    ("广西", "广西壮族自治区"),
    ("内蒙古", "内蒙古自治区"),
    ("新疆", "新疆维吾尔自治区"),
    ("宁夏", "宁夏回族自治区"),
    ("西藏", "西藏自治区"),
)
PROVINCE_SHORT_MAP: dict[str, str] = {
    "河北": "河北省",
    "山西": "山西省",
    "辽宁": "辽宁省",
    "吉林": "吉林省",
    "黑龙江": "黑龙江省",
    "江苏": "江苏省",
    "浙江": "浙江省",
    "安徽": "安徽省",
    "福建": "福建省",
    "江西": "江西省",
    "山东": "山东省",
    "河南": "河南省",
    "湖北": "湖北省",
    "湖南": "湖南省",
    "广东": "广东省",
    "海南": "海南省",
    "四川": "四川省",
    "贵州": "贵州省",
    "云南": "云南省",
    "陕西": "陕西省",
    "甘肃": "甘肃省",
    "青海": "青海省",
    "台湾": "台湾省",
}

# 全部省级简称/全称 -> 标准省全称
PROVINCE_NORMALIZE_MAP: dict[str, str] = {}
for _m in MUNICIPALITIES:
    PROVINCE_NORMALIZE_MAP[_m] = _m
for _k, _v in MUNICIPALITY_SHORT.items():
    PROVINCE_NORMALIZE_MAP[_k] = _v
for _k, _v in SPECIAL_REGIONS:
    PROVINCE_NORMALIZE_MAP[_k] = _v
for _k, _v in AUTONOMOUS_REGIONS:
    PROVINCE_NORMALIZE_MAP[_k] = _v
for _k, _v in PROVINCE_SHORT_MAP.items():
    PROVINCE_NORMALIZE_MAP[_k] = _v
    PROVINCE_NORMALIZE_MAP[_v] = _v

# ---------------------------------------------------------------------------
# 2. 全国地级市 / 自治州 / 地区 / 盟 + 高频电商县级市 -> (省全称, 规范城市名)
# ---------------------------------------------------------------------------
_PROVINCE_CITIES_RAW: dict[str, tuple[str, ...]] = {
    "河北省": (
        "石家庄市", "唐山市", "秦皇岛市", "邯郸市", "邢台市", "保定市", "张家口市",
        "承德市", "沧州市", "廊坊市", "衡水市",
        # 高频县级市
        "迁安市", "遵化市", "霸州市", "三河市", "涿州市", "定州市", "辛集市", "任丘市", "黄骅市", "泊头市", "武安市",
    ),
    "山西省": (
        "太原市", "大同市", "阳泉市", "长治市", "晋城市", "朔州市", "晋中市",
        "运城市", "忻州市", "临汾市", "吕梁市",
        "孝义市", "汾阳市", "介休市", "侯马市", "永济市", "河津市",
    ),
    "内蒙古自治区": (
        "呼和浩特市", "包头市", "乌海市", "赤峰市", "通辽市", "鄂尔多斯市",
        "呼伦贝尔市", "巴彦淖尔市", "乌兰察布市", "兴安盟", "锡林郭勒盟", "阿拉善盟",
        "满洲里市", "满洲里", "二连浩特市", "锡林浩特市",
    ),
    "辽宁省": (
        "沈阳市", "大连市", "鞍山市", "抚顺市", "本溪市", "丹东市", "锦州市",
        "营口市", "阜新市", "辽阳市", "盘锦市", "铁岭市", "朝阳市", "葫芦岛市",
        "海城市", "瓦房店市", "庄河市", "兴城市", "东港市", "大石桥市", "盖州市",
    ),
    "吉林省": (
        "长春市", "吉林市", "四平市", "辽源市", "通化市", "白山市", "松原市",
        "白城市", "延边朝鲜族自治州", "延吉市", "梅河口市", "公主岭市", "敦化市", "珲春市",
    ),
    "黑龙江省": (
        "哈尔滨市", "齐齐哈尔市", "鸡西市", "鹤岗市", "双鸭山市", "大庆市",
        "伊春市", "佳木斯市", "七台河市", "牡丹江市", "黑河市", "绥化市", "大兴安岭地区",
        "绥芬河市", "尚志市", "五常市", "安达市", "肇东市",
    ),
    "江苏省": (
        "南京市", "无锡市", "徐州市", "常州市", "苏州市", "南通市", "连云港市",
        "淮安市", "盐城市", "扬州市", "镇江市", "泰州市", "宿迁市",
        # 高频电商县级市
        "昆山市", "常熟市", "张家港市", "太仓市", "江阴市", "宜兴市", "丹阳市",
        "扬中市", "句容市", "靖江市", "泰兴市", "兴化市", "启东市", "如皋市",
        "海安市", "如东县", "东台市", "大丰区", "高邮市", "仪征市", "溧阳市",
        "邳州市", "新沂市",
    ),
    "浙江省": (
        "杭州市", "宁波市", "温州市", "嘉兴市", "湖州市", "绍兴市", "金华市",
        "衢州市", "舟山市", "台州市", "丽水市",
        # 高频电商县级市/强区
        "义乌市", "慈溪市", "余姚市", "诸暨市", "瑞安市", "乐清市", "永康市",
        "温岭市", "临海市", "玉环市", "桐乡市", "海宁市", "平湖市", "东阳市",
        "兰溪市", "建德市", "嵊州市", "龙港市", "龙泉市", "江山市", "嘉善县",
        "德清县", "安吉县", "长兴县", "苍南县", "平阳县", "宁海县", "象山县",
        "萧山区", "余杭区",
    ),
    "安徽省": (
        "合肥市", "芜湖市", "蚌埠市", "淮南市", "马鞍山市", "淮北市", "铜陵市",
        "安庆市", "黄山市", "滁州市", "阜阳市", "宿州市", "六安市", "亳州市",
        "池州市", "宣城市",
        "巢湖市", "桐城市", "天长市", "明光市", "宁国市", "广德市", "界首市", "无为市", "潜山市",
    ),
    "福建省": (
        "福州市", "厦门市", "莆田市", "三明市", "泉州市", "漳州市", "南平市",
        "龙岩市", "宁德市",
        # 高频电商县级市
        "晋江市", "石狮市", "南安市", "福清市", "长乐区", "福安市", "福鼎市",
        "龙海区", "武夷山市", "邵武市", "永安市", "漳平市", "德化县", "安溪县", "惠安县",
    ),
    "江西省": (
        "南昌市", "景德镇市", "萍乡市", "九江市", "新余市", "鹰潭市", "赣州市",
        "吉安市", "宜春市", "抚州市", "上饶市",
        "瑞昌市", "共青城市", "庐山市", "乐平市", "贵溪市", "瑞金市", "龙南市",
        "井冈山市", "丰城市", "樟树市", "高安市", "德兴市",
    ),
    "山东省": (
        "济南市", "青岛市", "淄博市", "枣庄市", "东营市", "烟台市", "潍坊市",
        "济宁市", "泰安市", "威海市", "日照市", "临沂市", "德州市", "聊城市",
        "滨州市", "菏泽市",
        "寿光市", "胶州市", "平度市", "莱西市", "龙口市", "莱阳市", "莱州市",
        "蓬莱区", "招远市", "栖霞市", "海阳市", "青州市", "诸城市", "安丘市",
        "高密市", "昌邑市", "曲阜市", "邹城市", "滕州市", "荣成市", "乳山市",
        "新泰市", "肥城市", "禹城市", "乐陵市", "临清市", "邹平市", "即墨区",
    ),
    "河南省": (
        "郑州市", "开封市", "洛阳市", "平顶山市", "安阳市", "鹤壁市", "新乡市",
        "焦作市", "濮阳市", "许昌市", "漯河市", "三门峡市", "南阳市", "商丘市",
        "信阳市", "周口市", "驻马店市", "济源市",
        "巩义市", "荥阳市", "新密市", "新郑市", "登封市", "偃师区", "舞钢市",
        "汝州市", "林州市", "卫辉市", "辉县市", "长垣市", "沁阳市", "孟州市",
        "禹州市", "长葛市", "义马市", "灵宝市", "邓州市", "永城市", "项城市",
    ),
    "湖北省": (
        "武汉市", "黄石市", "十堰市", "宜昌市", "襄阳市", "鄂州市", "荆门市",
        "孝感市", "荆州市", "黄冈市", "咸宁市", "随州市", "恩施土家族苗族自治州",
        "仙桃市", "潜江市", "天门市", "神农架林区",
        "大冶市", "丹江口市", "宜都市", "当阳市", "枝江市", "老河口市", "枣阳市",
        "宜城市", "钟祥市", "京山市", "应城市", "安陆市", "汉川市", "石首市",
        "洪湖市", "松滋市", "麻城市", "武穴市", "赤壁市", "广水市", "恩施市", "利川市",
    ),
    "湖南省": (
        "长沙市", "株洲市", "湘潭市", "衡阳市", "邵阳市", "岳阳市", "常德市",
        "张家界市", "益阳市", "郴州市", "永州市", "怀化市", "娄底市", "湘西土家族苗族自治州",
        "浏阳市", "宁乡市", "醴陵市", "湘乡市", "韶山市", "耒阳市", "常宁市",
        "武冈市", "邵东市", "汨罗市", "临湘市", "津市市", "沅江市", "资兴市",
        "祁阳市", "洪江市", "冷水江市", "涟源市", "吉首市",
    ),
    "广东省": (
        "广州市", "韶关市", "深圳市", "珠海市", "汕头市", "佛山市", "江门市",
        "湛江市", "茂名市", "肇庆市", "惠州市", "梅州市", "汕尾市", "河源市",
        "阳江市", "清远市", "东莞市", "中山市", "潮州市", "揭阳市", "云浮市",
        # 高频电商强市/强区
        "普宁市", "陆丰市", "台山市", "开平市", "鹤山市", "恩平市", "廉江市",
        "雷州市", "吴川市", "高州市", "化州市", "信宜市", "四会市", "兴宁市",
        "阳春市", "英德市", "连州市", "罗定市", "乐昌市", "南雄市",
        "顺德区", "南海区", "增城区", "番禺区", "白云区", "宝安区", "龙岗区", "龙华区", "潮南区", "潮阳区",
    ),
    "广西壮族自治区": (
        "南宁市", "柳州市", "桂林市", "梧州市", "北海市", "防城港市", "钦州市",
        "贵港市", "玉林市", "百色市", "贺州市", "河池市", "来宾市", "崇左市",
        "岑溪市", "东兴市", "桂平市", "北流市", "靖西市", "平果市", "宜州区", "合山市", "凭祥市", "横州市", "荔浦市",
    ),
    "海南省": (
        "海口市", "三亚市", "三沙市", "儋州市",
        "五指山市", "琼海市", "文昌市", "万宁市", "东方市",
    ),
    "四川省": (
        "成都市", "自贡市", "攀枝花市", "泸州市", "德阳市", "绵阳市", "广元市",
        "遂宁市", "内江市", "乐山市", "南充市", "眉山市", "宜宾市", "广安市",
        "达州市", "雅安市", "巴中市", "资阳市", "阿坝藏族羌族自治州", "甘孜藏族自治州", "凉山彝族自治州",
        "都江堰市", "彭州市", "邛崃市", "崇州市", "简阳市", "广汉市", "什邡市",
        "绵竹市", "江油市", "峨眉山市", "阆中市", "华蓥市", "万源市", "马尔康市", "康定市", "西昌市", "射洪市", "隆昌市", "会理市",
    ),
    "贵州省": (
        "贵阳市", "六盘水市", "遵义市", "安顺市", "毕节市", "铜仁市",
        "黔西南布依族苗族自治州", "黔东南苗族侗族自治州", "黔南布依族苗族自治州",
        "清镇市", "盘州市", "赤水市", "仁怀市", "兴义市", "兴仁市", "凯里市", "都匀市", "福泉市", "黔西市",
    ),
    "云南省": (
        "昆明市", "曲靖市", "玉溪市", "保山市", "昭通市", "丽江市", "普洱市",
        "临沧市", "楚雄彝族自治州", "红河哈尼族彝族自治州", "文山壮族苗族自治州",
        "西双版纳傣族自治州", "大理白族自治州", "德宏傣族景颇族自治州", "怒江傈僳族自治州", "迪庆藏族自治州",
        "安宁市", "宣威市", "腾冲市", "水富市", "澄江市", "楚雄市", "禄丰市",
        "个旧市", "开远市", "蒙自市", "弥勒市", "文山市", "景洪市", "大理市",
        "瑞丽市", "芒市", "泸水市", "香格里拉市",
    ),
    "西藏自治区": (
        "拉萨市", "日喀则市", "昌都市", "林芝市", "山南市", "那曲市", "阿里地区",
    ),
    "陕西省": (
        "西安市", "铜川市", "宝鸡市", "咸阳市", "渭南市", "延安市", "汉中市",
        "榆林市", "安康市", "商洛市",
        "兴平市", "彬州市", "韩城市", "华阴市", "子长市", "神木市", "府谷县", "旬阳市",
    ),
    "甘肃省": (
        "兰州市", "嘉峪关市", "金昌市", "白银市", "天水市", "武威市", "张掖市",
        "平凉市", "酒泉市", "庆阳市", "定西市", "陇南市", "临夏回族自治州", "甘南藏族自治州",
        "玉门市", "敦煌市", "华亭市", "临夏市", "合作市",
    ),
    "青海省": (
        "西宁市", "海东市", "海北藏族自治州", "黄南藏族自治州", "海南藏族自治州",
        "果洛藏族自治州", "玉树藏族自治州", "海西蒙古族藏族自治州",
        "格尔木市", "德令哈市", "茫崖市", "玉树市", "同仁市",
    ),
    "宁夏回族自治区": (
        "银川市", "石嘴山市", "吴忠市", "固原市", "中卫市",
        "灵武市", "青铜峡市",
    ),
    "新疆维吾尔自治区": (
        "乌鲁木齐市", "克拉玛依市", "吐鲁番市", "哈密市", "昌吉回族自治州",
        "博尔塔拉蒙古自治州", "巴音郭楞蒙古自治州", "阿克苏地区", "克孜勒苏柯尔克孜自治州",
        "喀什地区", "和田地区", "伊犁哈萨克自治州", "塔城地区", "阿勒泰地区",
        "石河子市", "阿拉尔市", "图木舒克市", "五家渠市", "北屯市", "铁门关市",
        "双河市", "可克达拉市", "昆玉市", "胡杨河市", "新星市", "库尔勒市",
        "阿克苏市", "库车市", "喀什市", "和田市", "伊宁市", "奎屯市", "霍尔果斯市",
        "塔城市", "乌苏市", "阿勒泰市", "昌吉市", "阜康市", "博乐市", "阿拉山口市",
    ),
    "台湾省": (
        "台北市", "新北市", "桃园市", "台中市", "台南市", "高雄市", "基隆市", "新竹市", "嘉义市",
    ),
}

# 直辖市主要辖区（用于无“省/市”前缀如「北京 朝阳」「上海 浦东」「重庆 渝北」及严格地址判定）
MUNICIPALITY_DISTRICTS: dict[str, tuple[str, ...]] = {
    "北京市": (
        "东城区", "西城区", "朝阳区", "丰台区", "石景山区", "海淀区", "门头沟区",
        "房山区", "通州区", "顺义区", "昌平区", "大兴区", "怀柔区", "平谷区", "密云区", "延庆区",
    ),
    "上海市": (
        "黄浦区", "徐汇区", "长宁区", "静安区", "普陀区", "虹口区", "杨浦区",
        "闵行区", "宝山区", "嘉定区", "浦东新区", "金山区", "松江区", "青浦区", "奉贤区", "崇明区",
    ),
    "天津市": (
        "和平区", "河东区", "河西区", "南开区", "河北区", "红桥区", "东丽区",
        "西青区", "津南区", "北辰区", "武清区", "宝坻区", "滨海新区", "宁河区", "静海区", "蓟州区",
    ),
    "重庆市": (
        "万州区", "涪陵区", "渝中区", "大渡口区", "江北区", "沙坪坝区", "九龙坡区",
        "南岸区", "北碚区", "綦江区", "大足区", "渝北区", "巴南区", "黔江区",
        "长寿区", "江津区", "合川区", "永川区", "南川区", "璧山区", "铜梁区",
        "潼南区", "荣昌区", "开州区", "梁平区", "武隆区",
    ),
}

# 自治州常见简称补充映射
_PREFECTURE_ALIASES: dict[str, tuple[str, str]] = {
    "延边": ("吉林省", "延边朝鲜族自治州"),
    "延边州": ("吉林省", "延边朝鲜族自治州"),
    "恩施": ("湖北省", "恩施土家族苗族自治州"),
    "恩施州": ("湖北省", "恩施土家族苗族自治州"),
    "湘西": ("湖南省", "湘西土家族苗族自治州"),
    "湘西州": ("湖南省", "湘西土家族苗族自治州"),
    "阿坝": ("四川省", "阿坝藏族羌族自治州"),
    "阿坝州": ("四川省", "阿坝藏族羌族自治州"),
    "甘孜": ("四川省", "甘孜藏族自治州"),
    "甘孜州": ("四川省", "甘孜藏族自治州"),
    "凉山": ("四川省", "凉山彝族自治州"),
    "凉山州": ("四川省", "凉山彝族自治州"),
    "黔西南": ("贵州省", "黔西南布依族苗族自治州"),
    "黔东南": ("贵州省", "黔东南苗族侗族自治州"),
    "黔南": ("贵州省", "黔南布依族苗族自治州"),
    "楚雄": ("云南省", "楚雄彝族自治州"),
    "红河": ("云南省", "红河哈尼族彝族自治州"),
    "文山": ("云南省", "文山壮族苗族自治州"),
    "西双版纳": ("云南省", "西双版纳傣族自治州"),
    "版纳": ("云南省", "西双版纳傣族自治州"),
    "大理": ("云南省", "大理白族自治州"),
    "德宏": ("云南省", "德宏傣族景颇族自治州"),
    "怒江": ("云南省", "怒江傈僳族自治州"),
    "迪庆": ("云南省", "迪庆藏族自治州"),
    "临夏": ("甘肃省", "临夏回族自治州"),
    "甘南": ("甘肃省", "甘南藏族自治州"),
    "海西": ("青海省", "海西蒙古族藏族自治州"),
    "海北": ("青海省", "海北藏族自治州"),
    "玉树": ("青海省", "玉树藏族自治州"),
    "果洛": ("青海省", "果洛藏族自治州"),
    "昌吉": ("新疆维吾尔自治区", "昌吉回族自治州"),
    "博尔塔拉": ("新疆维吾尔自治区", "博尔塔拉蒙古自治州"),
    "巴音郭楞": ("新疆维吾尔自治区", "巴音郭楞蒙古自治州"),
    "巴州": ("新疆维吾尔自治区", "巴音郭楞蒙古自治州"),
    "阿克苏": ("新疆维吾尔自治区", "阿克苏地区"),
    "克孜勒苏": ("新疆维吾尔自治区", "克孜勒苏柯尔克孜自治州"),
    "克州": ("新疆维吾尔自治区", "克孜勒苏柯尔克孜自治州"),
    "喀什": ("新疆维吾尔自治区", "喀什地区"),
    "和田": ("新疆维吾尔自治区", "和田地区"),
    "伊犁": ("新疆维吾尔自治区", "伊犁哈萨克自治州"),
    "塔城": ("新疆维吾尔自治区", "塔城地区"),
    "阿勒泰": ("新疆维吾尔自治区", "阿勒泰地区"),
    "大兴安岭": ("黑龙江省", "大兴安岭地区"),
    "神农架": ("湖北省", "神农架林区"),
    "锡林郭勒": ("内蒙古自治区", "锡林郭勒盟"),
    "兴安盟": ("内蒙古自治区", "兴安盟"),
    "阿拉善": ("内蒙古自治区", "阿拉善盟"),
    "阿里": ("西藏自治区", "阿里地区"),
    "浦东": ("上海市", "上海市"),
    "滨海新区": ("天津市", "天津市"),
}

# 易与普通词汇混淆的极短词，不参与无前缀独立地名反查
_AMBIGUOUS_SHORT_CITY_NAMES: frozenset[str] = frozenset({
    "海南", "吉林", "朝阳", "和平", "河北", "河南", "东城", "西城", "南开",
    "中山", "白银", "黑河", "黄山", "黄石", "通化", "四平", "大庆", "双鸭山",
    "安庆", "安阳", "安康", "安顺", "建德", "兴安", "保山", "永安", "龙岩",
    "长治", "大同", "阳泉", "长宁", "静安", "金山", "青浦", "大兴", "丰台",
    "平谷", "海东", "海北", "海西", "红河", "文山", "大理", "阿里", "天门",
    "随州", "永州", "清远", "河源", "江门", "茂名", "湛江", "阳江", "云浮",
})
# 注意：中山/大理/大同/大庆/清远/江门/湛江/茂名/阳江/河源/保山/龙岩/长治/黑河/黄石/黄山/随州/永州/安庆/安阳/安顺/安康/白银/天门
# 在大头笔或有省/转运/集包语境下都是标准城市！因此仅把真正高度歧义的词放进 _STRICT_BARE_SKIP：
_STRICT_BARE_SKIP: frozenset[str] = frozenset({
    "海南", "吉林", "河北", "河南", "东城", "西城", "和平", "阿里", "金山", "大同", "朝阳", "丰台", "大兴", "长宁",
})

# 构建 city_full_map（带后缀，如 "东莞市" -> ("广东省", "东莞市")）
# 和 city_short_map（不带后缀，如 "东莞" -> ("广东省", "东莞市")）
CITY_FULL_TO_PROV: dict[str, tuple[str, str]] = {}
CITY_SHORT_TO_PROV: dict[str, tuple[str, str]] = {}
PROVINCE_TO_CITY_NAMES: dict[str, set[str]] = {}

for _prov, _cities in _PROVINCE_CITIES_RAW.items():
    _cset = PROVINCE_TO_CITY_NAMES.setdefault(_prov, set())
    for _c in _cities:
        CITY_FULL_TO_PROV[_c] = (_prov, _c)
        _cset.add(_c)
        # 去掉末尾行政后缀生成简称
        _short = _c
        for _suf in ("自治州", "地区", "林区", "新区", "市", "区", "县", "盟"):
            if _short.endswith(_suf) and len(_short) - len(_suf) >= 2:
                _short = _short[: -len(_suf)]
                break
        if len(_short) >= 2:
            _cset.add(_short)
            if _short not in CITY_SHORT_TO_PROV:
                CITY_SHORT_TO_PROV[_short] = (_prov, _c)

for _alias, _pair in _PREFECTURE_ALIASES.items():
    CITY_SHORT_TO_PROV[_alias] = _pair
    CITY_FULL_TO_PROV.setdefault(_alias, _pair)
    PROVINCE_TO_CITY_NAMES.setdefault(_pair[0], set()).add(_alias)

# 直辖市辖区映射
MUNI_DISTRICT_TO_MUNI: dict[str, str] = {}
for _muni, _dists in MUNICIPALITY_DISTRICTS.items():
    for _d in _dists:
        MUNI_DISTRICT_TO_MUNI[_d] = _muni
        _ds = _d[:-1] if _d.endswith("区") and len(_d) >= 3 else _d
        if len(_ds) >= 2:
            MUNI_DISTRICT_TO_MUNI.setdefault(_ds, _muni)

# ---------------------------------------------------------------------------
# 3. 预编译高速正则（模块加载一次性编译，O(1) 复用，绝不减速）
# ---------------------------------------------------------------------------
_CITY_SUFFIX_RE = re.compile(r"^([\u4e00-\u9fa5]{2,12}?(?:自治州|地区|盟|市|林区))")
_DISTRICT_SUFFIX_RE = re.compile(r"^([\u4e00-\u9fa5]{2,8}?(?:新区|区|县|市|旗))")

# 所有已知地级/县级市全称（带 市/自治州/地区/盟）正则，用于无省前缀快速定位
_KNOWN_FULL_CITIES_SORTED = sorted(
    [k for k in CITY_FULL_TO_PROV if k.endswith(("市", "自治州", "地区", "盟", "林区"))],
    key=len,
    reverse=True,
)
_KNOWN_FULL_CITY_RE = re.compile(
    "(" + "|".join(re.escape(c) for c in _KNOWN_FULL_CITIES_SORTED) + ")"
)

# 不带后缀的知名城市简称正则（长度>=2，剔除高歧义词）
_KNOWN_SHORT_CITIES_SORTED = sorted(
    [k for k in CITY_SHORT_TO_PROV if len(k) >= 2 and k not in _STRICT_BARE_SKIP],
    key=len,
    reverse=True,
)
_KNOWN_SHORT_CITY_RE = re.compile(
    "(?<![\\u4e00-\\u9fa5])(" + "|".join(re.escape(c) for c in _KNOWN_SHORT_CITIES_SORTED) + ")(?![\\u4e00-\\u9fa5])"
)
# 大头笔/转运中心内允许紧跟“集/转/分拨/中转/包/仓/直发/网点/市/区/省”的城市简称
_HUB_CITY_RE = re.compile(
    "(" + "|".join(re.escape(c) for c in _KNOWN_SHORT_CITIES_SORTED) + r")(?=\s*(?:市|州|盟|地区|转运|分拨|中转|集包|集散|集|转|包|仓|网点|直发|分部|中心|\d|$|[-\s/·•*]))"
)

_ALL_PROV_TOKENS_SORTED = sorted(PROVINCE_NORMALIZE_MAP.keys(), key=len, reverse=True)
_PROV_AT_START_RE = re.compile(
    "^(" + "|".join(re.escape(p) for p in _ALL_PROV_TOKENS_SORTED) + ")"
)

# 明确的门牌/街道/隐私星号地址特征
_STRICT_STREET_SUFFIX_RE = re.compile(
    r"(?:街道|大道|中路|东路|西路|南路|北路|路\d|街\d|巷|弄|小区|花园|广场|大厦|公寓|宿舍|园区|科技园|工业园|村\d|组\d|"
    r"\d+\s*(?:号院|号楼|号|栋|幢|座|单元|室|楼|层|弄|巷)|\*{2,})"
)
_ADMIN_LEVEL2_RE = re.compile(r"[\u4e00-\u9fa5]{1,8}(?:自治州|地区|盟|市|新区|区|县|旗|镇|乡|街道)")
_PRODUCT_FALSE_POSITIVE_RE = re.compile(
    r"(?:大号|中号|小号|特大号|加大号|均号|型号|款号|货号|色号|尺码|老街|风味|特产|长绒棉|火锅|底料|腊肠|牙膏|白药|"
    r"内衣|文胸|内裤|T恤|卫衣|外套|短袖|长袖|长裤|四件套|三件套|礼盒|零食|坚果|茶叶|水果|苹果|大枣|葡萄干|核桃|"
    r"手机壳|手机膜|手机支架|电话手表|地址牌|地址贴|【\s*\d+\s*[件双盒套个只条支袋包瓶罐箱组台把本张副对根片卷份]\s*】|"
    r"[×xX\*]\s*\d+|\d+\s*(?:g|kg|ml|L|cm|mm|克|千克|毫升|升)\b)",
    re.IGNORECASE,
)


def lookup_city_to_province(city_token: str) -> tuple[str, str]:
    """通过城市全称或简称反查 (标准省全称, 标准城市名)；未命中返回 ('', '')。"""
    tok = (city_token or "").strip()
    if not tok:
        return "", ""
    if tok in CITY_FULL_TO_PROV:
        return CITY_FULL_TO_PROV[tok]
    if tok in CITY_SHORT_TO_PROV:
        return CITY_SHORT_TO_PROV[tok]
    if tok in MUNI_DISTRICT_TO_MUNI:
        muni = MUNI_DISTRICT_TO_MUNI[tok]
        return muni, muni
    if tok in MUNICIPALITY_SHORT:
        m = MUNICIPALITY_SHORT[tok]
        return m, m
    if tok in MUNICIPALITIES:
        return tok, tok
    return "", ""


# A negative test only. Preserve the existing precedence, including
# the uncommon city suffixes, whenever a place name might be present.
_PLACE_LEAD = re.compile("[" + re.escape("".join(sorted({s[0] for s in (
    *_KNOWN_FULL_CITIES_SORTED, *_KNOWN_SHORT_CITIES_SORTED, *_ALL_PROV_TOKENS_SORTED,
    *MUNICIPALITY_SHORT, *MUNICIPALITIES, *(p for p, _ in SPECIAL_REGIONS)
) if s}))) + "]")
_MUNICIPALITY_RE = tuple((re.compile(
    rf"(?<![\u4e00-\u9fa5]){re.escape(short)}(?=\s*(?:市|转运|分拨|集包|集|转|仓|\*|$|[-\s/·•]))"), muni)
    for short, muni in MUNICIPALITY_SHORT.items())


def parse_province_city_enhanced(text: str, *, allow_city_only: bool = True) -> tuple[str, str]:
    """增强版中国 (省份, 城市) 解析（兼容无“省/市”简写、隐私面单 ***、地级市/高频县级市反查省）。

    示例：
    - '广东省汕头市潮南区陈店镇' -> ('广东省', '汕头市')
    - '广东 东莞 ***' -> ('广东省', '东莞市')
    - '上海 ***' -> ('上海市', '上海市')
    - '云南 曲靖' -> ('云南省', '曲靖市')
    - '广西 南宁' -> ('广西壮族自治区', '南宁市')
    - '新疆 乌鲁木齐' -> ('新疆维吾尔自治区', '乌鲁木齐市')
    - '内蒙古 包头' -> ('内蒙古自治区', '包头市')
    - '北京 朝阳' -> ('北京市', '北京市')
    - '义乌' / '浙江 义乌' -> ('浙江省', '义乌市')
    - '东莞转运中心' -> ('广东省', '东莞市')
    """
    raw = (text or "").strip()
    if not raw:
        return "", ""
    # 剥离常见引导前缀（如 收货地址: / 地址: / 目的地:）
    clean = re.sub(r"^(?:收货地址|收件地址|详细地址|目的地|地址|发往|寄往)\s*[:：]\s*", "", raw)
    clean = re.sub(r"^[\s,，:：·•\-/]+", "", clean).strip()
    if not clean:
        return "", ""

    if not _PLACE_LEAD.search(clean):
        if allow_city_only and (suffix := _CITY_SUFFIX_RE.match(clean)):
            return "", suffix.group(1)
        return "", ""

    # 1. 特别行政区
    for prefix, norm in SPECIAL_REGIONS:
        if clean.startswith(prefix):
            return norm, norm

    # 2. 直辖市（全称或简称，后可跟 ***、空格、区名或直辖市重复）
    for muni in MUNICIPALITIES:
        if clean.startswith(muni):
            return muni, muni
    for short, muni in MUNICIPALITY_SHORT.items():
        if clean.startswith(short):
            after = clean[len(short) :]
            # 防止把「重庆老街火锅底料」当成重庆市地址
            if not after or re.match(r"^(?:市|[\s,，·•/\-*]|(?:" + "|".join(re.escape(d.rstrip("区")) for d in MUNICIPALITY_DISTRICTS.get(muni, ())) + r"))", after):
                return muni, muni
            if _ADMIN_LEVEL2_RE.match(after) or _STRICT_STREET_SUFFIX_RE.search(after):
                return muni, muni

    # 3. 省 / 自治区开头（全称或简称）
    province = ""
    rest = clean
    m_prov = _PROV_AT_START_RE.match(clean)
    if m_prov:
        p_tok = m_prov.group(1)
        cand_prov = PROVINCE_NORMALIZE_MAP.get(p_tok, "")
        after = clean[m_prov.end() :]
        # 若使用简称（如 广东/新疆），避免把商品词直接命中，检查后续字符是否像地名/空白/星号/行政区
        is_short = p_tok != cand_prov
        if cand_prov:
            if not is_short or not after or after[0] in " \t,，·•/-*":
                province = cand_prov
                rest = after.lstrip(" \t,，·•/-")
            else:
                # 无空格紧跟：检查后面是否以该省已知城市、自治州或市/区/县开头
                prov_cities = PROVINCE_TO_CITY_NAMES.get(cand_prov, set())
                matched_known = any(after.startswith(cn) for cn in prov_cities)
                if matched_known or _CITY_SUFFIX_RE.match(after):
                    province = cand_prov
                    rest = after

    if province:
        if not rest or rest.startswith("*"):
            return province, ""

        # 3a. 优先匹配该省已知城市全称或简称（支持无“市”字样：云南 曲靖 / 广东 东莞 / 内蒙古 包头 / 新疆 乌鲁木齐 / 浙江 义乌）
        prov_city_cands = sorted(PROVINCE_TO_CITY_NAMES.get(province, set()), key=len, reverse=True)
        for cn in prov_city_cands:
            if rest.startswith(cn):
                mapped = CITY_FULL_TO_PROV.get(cn) or CITY_SHORT_TO_PROV.get(cn)
                if mapped and mapped[0] == province:
                    return province, mapped[1]

        # 3b. 通用后缀匹配（兜底未收录的罕见地名）
        m_city = _CITY_SUFFIX_RE.match(rest)
        if m_city:
            return province, m_city.group(1)
        m_dist = _DISTRICT_SUFFIX_RE.match(rest)
        if m_dist:
            return province, m_dist.group(1)

        # 3c. 首段空格切分后再查一次（如 "广东  东莞 ***"）
        first_tok = re.split(r"[\s,，·•/\-*]+", rest, maxsplit=1)[0]
        if first_tok:
            p2, c2 = lookup_city_to_province(first_tok)
            if p2 == province and c2:
                return province, c2
        return province, ""

    # 4. 无省前缀时：通过已知地级市 / 县级市反查省份（如大头笔仅有「东莞」「苏州」「义乌」「成都转运」）
    if allow_city_only:
        m_full = _KNOWN_FULL_CITY_RE.search(clean)
        if m_full:
            p_hit, c_hit = CITY_FULL_TO_PROV[m_full.group(1)]
            return p_hit, c_hit

        # 仅在整体不是商品描述时做无后缀城市简称反查
        if not _PRODUCT_FALSE_POSITIVE_RE.search(clean):
            m_hub = _HUB_CITY_RE.search(clean)
            if m_hub:
                p_hit, c_hit = CITY_SHORT_TO_PROV[m_hub.group(1)]
                return p_hit, c_hit

            m_short = _KNOWN_SHORT_CITY_RE.search(clean)
            if m_short:
                p_hit, c_hit = CITY_SHORT_TO_PROV[m_short.group(1)]
                return p_hit, c_hit

            # 纯直辖市名单独出现或带分隔符
            for pattern, muni in _MUNICIPALITY_RE:
                if pattern.search(clean):
                    return muni, muni

        # 兜底：通用“XX市”格式（保留旧 parse_province_city 兼容行为）
        m_city_only = _CITY_SUFFIX_RE.match(clean)
        if m_city_only:
            cand = m_city_only.group(1)
            if cand in CITY_FULL_TO_PROV:
                return CITY_FULL_TO_PROV[cand]
            return "", cand

    return "", ""


def is_likely_address_line(text: str) -> bool:
    """严格判定一行文本是否为收寄地址行（用于拦截 PII 混入商品区，绝不误杀含地名商品）。

    严格保护：
    - 「新疆长绒棉四件套大号」「广东风味腊肠礼盒小号」「重庆老街火锅底料500g」「云南白药牙膏」-> False
    - 「广东省深圳市南山区科技园南路88号」「广东 东莞 ***」「北京市朝阳区建国路88号」「上海 ***」-> True
    """
    s = (text or "").strip()
    if not s or len(s) < 3:
        return False

    # 如果包含明确商品特征（数量/规格/计量单位/商品后缀词）且不含星号脱敏与显式地址前缀，绝不当地址误杀
    has_explicit_addr_prefix = bool(re.match(r"^(?:收货地址|收件地址|寄件地址|联系地址|详细地址)\s*[:：]", s))
    if has_explicit_addr_prefix:
        return True

    has_product_signal = bool(_PRODUCT_FALSE_POSITIVE_RE.search(s))
    has_masked_addr = bool(re.search(r"\*{2,}", s))
    has_street_door = bool(_STRICT_STREET_SUFFIX_RE.search(s))

    # 剥离可能的 "地址:" 前缀（注意不匹配 "地址牌"）
    body = re.sub(r"^(?:收货地址|收件地址|寄件地址|地址)\s*[:：]\s*", "", s).strip()
    prov, city = parse_province_city_enhanced(body, allow_city_only=False)

    if prov:
        # 情况 A：隐私面单地址，如 "广东 东莞 ***" / "上海 ***" / "广东省 深圳市 ***"
        if has_masked_addr:
            return True
        # 情况 B：包含明确街道/门牌/小区/楼栋号（且不含商品数量单位误撞）
        if has_street_door and not has_product_signal:
            return True
        # 情况 C：省 + 合法城市/区县（且含完整行政后缀或二级行政区，如 广东省深圳市南山区... / 北京市朝阳区...）
        if city and not has_product_signal:
            # 确认 body 内确实出现二级行政区（市/区/县/自治州/街道/镇）或显式 "省/自治区"
            if re.search(r"(?:省|自治区|特别行政区|市|区|县|自治州|镇|乡|街道)", body):
                # 排除类似 "广东东莞产" / "浙江义乌发" 的极短产地词（要求至少2个行政级或长度>=6且以行政结构开头）
                admin_hits = re.findall(r"(?:省|自治区|市|自治州|地区|盟|新区|区|县|镇|乡|街道|路|街|村|号|栋|室)", body)
                if len(admin_hits) >= 2:
                    return True
                # 或纯 "广东 东莞" / "云南 曲靖" 且整行长度 <= 10 且无其他商品词
                compact = re.sub(r"\s+", "", body)
                if len(compact) <= 10 and (city in compact or city.rstrip("市") in compact):
                    return True
    else:
        # 无省前缀，但有「已知城市全称 + 区/县 + 街道/门牌」（如 "深圳市南山区科技园南路88号"）
        if not has_product_signal and has_street_door:
            if _KNOWN_FULL_CITY_RE.search(body) and re.search(r"(?:区|县|镇|街道)", body):
                return True
            # 或以直辖市辖区+门牌开头（如 "朝阳区建国路88号"）
            for d_full in MUNI_DISTRICT_TO_MUNI:
                if d_full.endswith("区") and body.startswith(d_full):
                    return True

    return False


def extract_safe_province_city_from_texts(
    texts: Sequence[str],
    *,
    prioritize_full: bool = True,
) -> tuple[str, str]:
    """从一组文本行（如大头笔/集包地/上联地址区/OCR 片段）中仅提取安全的 (province, city)。

    严格零 PII：调用方在提取后立即丢弃原始文本，本函数绝不返回任何街道、姓名或手机号。
    """
    best_prov = ""
    best_city = ""
    # Pass 1: 优先找同时含省+市（最可靠）
    for raw in texts:
        s = (raw or "").strip()
        if not s:
            continue
        p, c = parse_province_city_enhanced(s, allow_city_only=True)
        if p and c:
            if prioritize_full:
                return p, c
            best_prov, best_city = p, c
            break
        if p and not best_prov:
            best_prov = p
        if c and not best_city:
            best_city = c

    # Pass 2: 若首轮只找到省或只找到市，尝试逐行内部扫描（应对 "123-456 广东 东莞" 或 "集包：苏州转运" 等前缀夹带）
    if not (best_prov and best_city):
        for raw in texts:
            s = (raw or "").strip()
            if not s or not _PLACE_LEAD.search(s) or _PRODUCT_FALSE_POSITIVE_RE.search(s):
                continue
            # 去掉三段码/数字前缀与标点后再试
            stripped = re.sub(r"^[A-Za-z0-9\-_/\[\]\s]+", "", s).strip()
            if stripped and stripped != s:
                p, c = parse_province_city_enhanced(stripped, allow_city_only=True)
                if p and c:
                    return p, c
                if p and not best_prov:
                    best_prov = p
                if c and not best_city:
                    best_city = c

            # 尝试在行内直接找已知城市全称或大头笔城市简称
            m_full = _KNOWN_FULL_CITY_RE.search(s)
            if m_full:
                p2, c2 = CITY_FULL_TO_PROV[m_full.group(1)]
                if not best_prov or best_prov == p2:
                    return p2, c2

            m_hub = _HUB_CITY_RE.search(s)
            if m_hub:
                p2, c2 = CITY_SHORT_TO_PROV[m_hub.group(1)]
                if not best_prov or best_prov == p2:
                    return p2, c2

            # 行内匹配省简称 + 空格/直连 + 城市
            for p_tok in _ALL_PROV_TOKENS_SORTED:
                idx = s.find(p_tok)
                if idx >= 0:
                    sub = s[idx:]
                    p2, c2 = parse_province_city_enhanced(sub, allow_city_only=False)
                    if p2 and c2:
                        return p2, c2
                    if p2 and not best_prov:
                        best_prov = p2

    # Pass 3: 若只有 city 没有 province，做一次反查补省
    if best_city and not best_prov:
        p3, c3 = lookup_city_to_province(best_city)
        if p3:
            return p3, c3 or best_city

    return best_prov, best_city
