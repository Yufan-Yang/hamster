# 拾光页面操作回归 · 2026-12-26

## 操作约定

- 浏览器后退和 Esc 从当前最上层开始。文件预览、移动目标选择、删除确认、合集表单、提问里的任务面板各自先退出。点「关闭」直接关闭该窗口。
- 打开相似视频后，返回原视频、分 P 和播放位置。普通切分 P 和连播不增加返回步骤。从个人合集开始播放时，返回原合集并恢复勾选。
- 直播记录只在同场有多段时显示「上一段」和「下一段」。切段后返回一次就回到展开的场次。加载失败时可在原窗口重新加载。
- 追更页顶部搜索仅筛选当前创作者和平台。收件箱从「追更 → 来源与新内容」打开。切回片库后不带入创作者筛选词。
- 随记提交未收到确认时保留草稿。同一页面内，账号、文字、时间和附件不变的重试复用提交编号。提交中继续写的下一条草稿不会被迟到的成功响应清空。
- 资源页保留整机汇总。普通会话的任务明细和重试权限按当前归属及可见性检查，管理员和已授权计算端保留管理能力。

## 回归范围

| 页面 | 可重复操作和预期 | 用例 |
| --- | --- | --- |
| 片库、搜索、筛选 | 切换栏目、排序和视图，后退时页面、筛选结果和地址一致。进入详情再返回，保留已加载的页和焦点 | classic_home_browser、library_views_browser、library_selection_browser |
| 追更、来源、传输 | 筛选创作者，进出收件箱，快速切换传输标签。旧响应不覆盖新列表，轮询不夺走输入焦点 | navigation_steps_browser、sub_pause_browser、management_panels_browser、transfers_browser |
| 文件、回收站、稍后看 | 预览或移动时退一步，取消删除，取消合集编辑，从合集打开视频再返回。恢复原位置和选择 | file_collection_steps_browser、file_batch_move_browser、file_preview_browser、personal_collections_browser |
| 视频、学习导图、随记出处 | 切分 P、定位播放、打开导图、切要点、打开相似视频再返回。保留原播放位置和导图草稿 | player_context_browser、player_actions_browser、media_resume_browser、background_audio_browser |
| 随记、书架 | 编辑「那年今天」和普通记录，模拟服务端已保存但回包丢失。切换栏目后迟到的书籍响应不得打开阅读器 | navigation_steps_browser、note_sources、note_upgrade_matrix、reader_return_browser |
| 添加、账号、直播、问拾光 | 失败后保留输入，切换账号隔离草稿，查看记录，退出任务面板后保留提问 | usability_browser、goals_browser、intelligence_browser、navigation_steps_browser |
| 直播记录 | 用两个账号验证录播首尾字节范围和访问限制。播放 20 秒测试片，跳到第 12 秒，来回切段后返回。移走原片后缓存不得继续播放，放回后在原窗口重试 | live_archive_browser |
| 资源、每周总结、设备 | 统计失败可重试，明细在资源窗口前方，退出返回原入口。失去权限后清除截图和不可见任务详情 | navigation_steps_browser、devices_browser、management_panels_browser、task_board_privacy |

用例位于 tests 目录。navigation_steps_browser.py 和 live_archive_browser.py 可用 CHROMIUM 或 WEBKIT 指定浏览器可执行文件。前者分别跑 390 和 1440 像素视口，后者跑 390 像素视口。WebKit 测试不能替代 iPhone 真机验证。

另在临时库以 390 和 1440 像素视口验证了分享流程。创建链接、领取、切换分 P、阻止第二位访问者、解除绑定和撤销均通过。分享链接仅用于本机测试。

局域网入口使用新的未登录浏览器会话，只操作可见页面、筛选和返回。账号写入、文件操作、任务重试、媒体播放、权限切换和故障模拟在隔离库执行。导图和相似视频的部分接口使用固定响应，播放使用测试媒体。未操作真实电视、提交下载、发送外部消息或生成付费任务。
