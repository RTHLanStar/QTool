"""各 QQ 业务站点的快速登录参数。

u1 决定登录完成后 cookie 落在哪个域；pt_aid/daid 是腾讯登录组件对应该站的参数。
大部分站点可以用 keyindex=19 的 clientkey 直接换票。
"""

SITES = {
    "qzone": {
        "name": "QQ空间",
        "u1": "https://qzs.qq.com/qzone/v5/loginsucc.html?para=izone",
        "pt_aid": "549000912",
        "daid": "5",
        "cookie_domain": "qzone.qq.com",
    },
    "vip": {
        "name": "QQ会员",
        "u1": "https://vip.qq.com/loginsuccess.html",
        "pt_aid": "8000201",
        "daid": "18",
        "cookie_domain": "vip.qq.com",
    },
    "qun": {
        "name": "QQ群",
        "u1": "https://qun.qq.com/",
        "pt_aid": "715030901",
        "daid": "73",
        "cookie_domain": "qun.qq.com",
    },
    "ti": {
        "name": "手机QQ",
        "u1": "https://ti.qq.com/qqlevel/index?_wv=3&_wwv=1&tab=7&source=1",
        "pt_aid": "809041606",
        "daid": "338",
        "cookie_domain": "ti.qq.com",
    },
    "graph": {
        "name": "QQ互联",
        "u1": "https://graph.qq.com/oauth2.0/login_jump",
        "pt_aid": "716027609",
        "daid": "383",
        "cookie_domain": "graph.qq.com",
    },
    "video": {
        "name": "腾讯视频",
        "u1": "https://graph.qq.com/oauth2.0/login_jump",
        "pt_aid": "716027609",
        "daid": "383",
        "cookie_domain": "video.qq.com",
        "oauth_client_id": "101483052",
        "oauth_redirect_uri": (
            "https://access.video.qq.com/user/auth_login"
            "?vappid=11059694&vsecret=fdf61a6be0aad57132bc5cdf78ac30145b6cd2c1470b0cfe"
            "&raw=1&type=qq&appid=101483052"
        ),
    },
}


def get_site(key: str) -> dict:
    site = SITES.get(key)
    if not site:
        raise KeyError(f"未知站点: {key}")
    return site
