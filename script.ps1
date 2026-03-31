
$content = Get-Content -Raw "c:\Coder\ai-clipper\frontend\index.html"
$content = $content -replace "(?s)<!-- History -->.*?<!-- Branding Kit -->", "</div>`n`n        <!-- History -->`n        <section id=`"historySection`" class=`"section-block hidden view-section`">`n            <div class=`"card-head`" style=`"margin-bottom:.8rem`">"
Set-Content "c:\Coder\ai-clipper\frontend\index.html" $content

