# 拾光页面操作回归 · 2026-12-26

## 操作约定

- 浏览器后退和 Esc 从当前最上层开始。文件预览、移动目标选择、删除确认、合集表单、提问里的任务面板各自先退出。点「关闭」直接关闭该窗口。
- 桌面端「追更」和「稍后看与合集」固定在左侧「片库」下。手机端「管理」按任务分组。管理、搜索选项和排序菜单打开时，后退先收起菜单，焦点回到原入口。
- 从片库、书架、随记切到另一栏目时，搜索框回到该栏目默认状态。用后退回到原栏目时，恢复原来的搜索。点击「片库」可以离开组合筛选。
- 设备列表按账号及当前可见范围统计，浏览器和该设备绑定的快捷指令按同一组筛选。在数据库分页前过滤。设备名只在本页内存中保留，刷新后需从账号重新选择。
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

## 补充交互验收

| 操作 | 通过条件 | 用例 |
| --- | --- | --- |
| 从书架打开管理、搜索或排序菜单，按后退；从组合筛选点片库 | 只退出当前一步，焦点回到菜单入口。回到片库后切换栏目，旧筛选不再自动出现 | workspace_switch_browser、classic_home_browser |
| 在片库勾选视频，再打开「筛选与视图」 | 旧勾选清空，原批量操作栏隐藏，移入回收站按钮禁用。后退一次返回片库，不恢复勾选 | workspace_switch_browser |
| 在第二台设备加载至 60 项，勾选一项，切到第一台后再后退 | 第一台列表中无旧勾选，移入回收站不可用。返回第二台仍显示已加载的 60 项。权限外、已取消、隐藏的项目均不计入设备数量 | workspace_switch_browser、library_search |
| 换账号、取消修改密码、延迟返回设备列表 | 新账号看不到旧下载地址。退出密码表单后清空输入，保留账号页。迟到的设备列表不会重新打开窗口 | account_steps_browser、edit_steps_browser |
| 打开分享和投屏，切换分 P、换集 | 操作出现在当前窗口内，返回后焦点回到「更多」。播放期间保持倍速，退出播放后重置 | player_context_browser、player_actions_browser |
| 在 104 项文件中选择末项，再取消批量操作 | 不丢已加载文件，操作栏可见。收藏目录返回收藏列表。勾选回收站项目时隐藏整页清空入口 | file_collection_steps_browser、trash_ui |
| 新建合集并加入当前选中内容 | 一次提交完成两步。创建成功、加入失败时只重试加入 | personal_collections_ui、file_collection_steps_browser |
| 编辑随记期间切换到下一条，提交追更后继续输入或切换栏目 | 旧回包不覆盖新草稿，也不会强制跳回追更 | edit_steps_browser |
| 修改书名遇到 503，切换阅读状态，再关闭详情 | 失败显示原因并保留书名。更新状态不覆盖输入，延迟回包不重开详情，前一个下载请求不清空新链接 | book_steps_browser |

用例位于 tests 目录。navigation_steps_browser.py 和 live_archive_browser.py 可用 CHROMIUM 或 WEBKIT 指定浏览器可执行文件。前者分别跑 390 和 1440 像素视口，后者跑 390 像素视口。WebKit 测试不能替代 iPhone 真机验证。

另在临时库以 390 和 1440 像素视口验证了分享流程。创建链接、领取、切换分 P、阻止第二位访问者、解除绑定和撤销均通过。分享链接仅用于本机测试。

局域网入口使用新的未登录浏览器会话，只操作可见页面、筛选和返回。账号写入、文件操作、任务重试、媒体播放、权限切换和故障模拟在隔离库执行。导图和相似视频的部分接口使用固定响应，播放使用测试媒体。未操作真实电视、提交下载、发送外部消息或生成付费任务。
