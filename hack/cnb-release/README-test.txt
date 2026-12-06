Rainbond 完整测试包（仅供测试，请勿用于生产环境）

请在独立 Linux 测试机或测试集群的首个 server 节点操作；单机测试就是这台机器。
Intel、AMD 服务器选 amd64 包，ARM 服务器选 arm64 包。
所有测试节点必须与所选包的 CPU 架构一致，不支持混合架构节点。

1. 下载所选测试包及同名 .sha256 文件，放在同一目录。
   解压需要 zstd，先确认 zstd --version 能正常运行；若没有，请先通过测试机的软件源安装。
   将下面第一行引号内的内容换成实际下载的包名，再执行：

   test_package="实际下载的测试包文件名.tar.zst"
   sha256sum -c "${test_package}.sha256"
   tar --zstd -xf "$test_package"
   cd "${test_package%.tar.zst}"

2. 先检查包是否完整：
   bash test-install.sh verify

3. 复制配置文件，再按中文注释填写测试节点地址及 SSH 账号信息：
   cp cluster.yaml.example cluster.yaml
   密码只保存在你自己的配置文件中，不要发送到对话里。版本和包目录字段不要修改。

4. 在首个 server 节点以 root 或 sudo 安装平台；如果已经使用 root 登录，可去掉 sudo：
   sudo bash test-install.sh install cluster.yaml

5. 平台安装成功后，启用包内的源码构建资源：
   sudo bash test-install.sh sourcebuild cluster.yaml

测试版本看包名；配置中的资源版本标记用于完整性校验，不代表正式发布。
本包不会使用 latest，也不会在本地镜像缺失时改用线上镜像。
本包不承诺提供所有 Linux 系统的离线 rpm/deb；测试机的系统依赖需先准备好。
应用代码自身的 npm、Maven、pip、Go、NuGet 依赖仍需有可访问的依赖源。
