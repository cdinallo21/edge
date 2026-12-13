d=open('src/snapshot_data.js').read()
a=open('src/app.js.tmpl').read().replace('/*DATA*/',d)
s=open('src/shell.html').read().replace('/*APP*/',a)
open('index.html','w').write(s)
