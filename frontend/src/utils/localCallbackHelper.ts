/** 生成本机回调助手命令：监听本机回调端口并 302 转交给应用。
 *
 * 服务端部署时，平台授权页会跳到/提交到用户本机 loopback 地址（如
 * 127.0.0.1:18080、localhost:10101），服务器收不到回调。用户在 Windows 本机
 * 运行本助手后，助手按原路径接收 GET query 或 POST 表单，拼上流程 ID 后
 * 302 跳回应用的同源 GET 回调端点完成换票。脚本经 UTF-16LE Base64 编码成
 * 单行 -EncodedCommand，无需下载文件或安装依赖。
 */
export type LocalCallbackHelperOptions = {
  endpoint: string;
  port?: number;
  path?: string;
  origin?: string;
  flowId?: string;
  doneParam?: string;
};

function psQuote(value: string): string {
  return `'${String(value).replace(/'/g, "''")}'`;
}

function utf16leBase64(text: string): string {
  const bytes = new Uint8Array(text.length * 2);
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    bytes[i * 2] = code & 0xff;
    bytes[i * 2 + 1] = code >> 8;
  }
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

/** 构建给用户复制到 PowerShell 的单行命令。 */
export function buildLocalCallbackCommand(opts: LocalCallbackHelperOptions): string {
  const origin = (opts.origin || window.location.origin).replace(/\/+$/, "");
  const port = Number(opts.port) || 10101;
  const listenPath = opts.path || "/callback";
  const targetPath = opts.endpoint.startsWith("/") ? opts.endpoint : `/${opts.endpoint}`;
  const flowId = opts.flowId || "";
  const doneParam = opts.doneParam || "";
  const script = `$ErrorActionPreference='Stop'
$origin=${psQuote(origin)}
$port=${port}
$path=${psQuote(listenPath)}
$targetPath=${psQuote(targetPath)}
$flowId=${psQuote(flowId)}
$doneParam=${psQuote(doneParam)}
$sep=[string][char]13+[char]10
$l4=[Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,$port)
$l6=$null
$l4.Start()
try{$l6=[Net.Sockets.TcpListener]::new([Net.IPAddress]::IPv6Loopback,$port);$l6.Start()}catch{$l6=$null}
Write-Host '本机回调助手已启动：请回到网页打开授权页面完成登录，收到回调后本窗口会自动退出。' -ForegroundColor Green
try{
while($true){
if($l4.Pending()){$c=$l4.AcceptTcpClient()}
elseif($l6 -and $l6.Pending()){$c=$l6.AcceptTcpClient()}
else{Start-Sleep -Milliseconds 50;continue}
try{
$c.ReceiveTimeout=1500
$s=$c.GetStream()
$r=New-Object IO.StreamReader($s,[Text.Encoding]::ASCII,$false,1,$true)
$first=$r.ReadLine()
$len=0
while(($line=$r.ReadLine())){
if($line.StartsWith('Content-Length:',[StringComparison]::OrdinalIgnoreCase)){
$n=0
if([int]::TryParse($line.Substring(15).Trim(),[ref]$n)){$len=$n}
}
}
$body=''
if($len -gt 0){
$cb=New-Object char[] $len
$read=0
while($read -lt $len){
$n=$r.Read($cb,$read,$len-$read)
if($n -le 0){break}
$read+=$n
}
if($read -gt 0){$body=-join $cb[0..($read-1)]}
}
$parts=$first -split ' '
$linePath=''
if($parts.Length -ge 2){$linePath=$parts[1]}
$q=''
$qi=$linePath.IndexOf('?')
if($qi -ge 0){$q=$linePath.Substring($qi+1);$linePath=$linePath.Substring(0,$qi)}
if($body){$q=$body}
if($q -and $linePath -eq $path){
$target=$origin+$targetPath+'?'+$q
if($flowId){$target=$target+'&__flow_id='+[uri]::EscapeDataString($flowId)}
$resp='HTTP/1.1 302 Found'+$sep+'Location: '+$target+$sep+'Cache-Control: no-store'+$sep+'Content-Length: 0'+$sep+'Connection: close'+$sep+$sep
$o=[Text.Encoding]::ASCII.GetBytes($resp)
$s.Write($o,0,$o.Length)
$s.Flush()
$c.Close()
$done=$true
if($doneParam){$done=[bool]($q -match ('(^|&)'+[regex]::Escape($doneParam)+'='))}
if($done){break}
continue
}
$resp='HTTP/1.1 404 Not Found'+$sep+'Content-Length: 0'+$sep+'Connection: close'+$sep+$sep
$o=[Text.Encoding]::ASCII.GetBytes($resp)
$s.Write($o,0,$o.Length)
$s.Flush()
$c.Close()
}catch [IO.IOException]{try{$c.Close()}catch{}}
}
}finally{if($l6){$l6.Stop()};$l4.Stop()}
Write-Host '已收到登录回调并转交网页，请回到原页面查看结果。' -ForegroundColor Green`;
  return `powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand ${utf16leBase64(script)}`;
}
