/** 生成本机回调助手命令：监听本机回调端口，把华为 POST 表单转成 302 跳回应用。
 *
 * DevEco 1008 授权页会把 tempToken 以 POST 表单提交到 http://localhost:10101/callback，
 * 浏览器地址栏里没有参数；服务端部署无法监听用户本机，因此需要用户在本机运行这个小助手。
 * 脚本用 PowerShell 编写（Windows 自带），经 UTF-16LE Base64 编码成单行 -EncodedCommand，
 * 用户复制到 PowerShell 即可，无需下载文件或安装依赖。
 */
export type LocalCallbackHelperOptions = {
  endpoint: string;
  port?: number;
  path?: string;
  origin?: string;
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
  const script = `$ErrorActionPreference='Stop'
$origin=${psQuote(origin)}
$port=${port}
$path=${psQuote(listenPath)}
$targetPath=${psQuote(targetPath)}
$sep=[string][char]13+[char]10
$l4=[Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,$port)
$l6=$null
$l4.Start()
try{$l6=[Net.Sockets.TcpListener]::new([Net.IPAddress]::IPv6Loopback,$port);$l6.Start()}catch{$l6=$null}
Write-Host 'DevEco 回调助手已启动：请回到网页打开授权页面完成登录，成功后本窗口会自动退出。' -ForegroundColor Green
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
$resp='HTTP/1.1 302 Found'+$sep+'Location: '+$target+$sep+'Cache-Control: no-store'+$sep+'Content-Length: 0'+$sep+'Connection: close'+$sep+$sep
$o=[Text.Encoding]::ASCII.GetBytes($resp)
$s.Write($o,0,$o.Length)
$s.Flush()
$c.Close()
break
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
