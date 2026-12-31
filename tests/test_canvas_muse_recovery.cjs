const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../static/canvas.html'), 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
scripts.forEach(([, script]) => new vm.Script(script));
const museScript = scripts.find(([, script]) => script.includes("const endpoint = '/api/muse-video'"))[1];

const completedJobs = [
        {job_id:'done', node_id:'video', output_node_id:'out', status:'completed', output_url:'/output/muse_video/done.mp4'},
        {job_id:'orphan', node_id:'video', output_node_id:'gone', status:'completed', output_url:'/output/muse_video/orphan.mp4'}
];

function mount({jobs = completedJobs, savedNodes, storage = new Map(), status = {ok:true}, loginStatus = {ok:true, logged_in:true}} = {}) {
    const calls = [];
    const output = {id:'out', type:'output', images:[{url:'/output/newer.mp4'}]};
    function element() {
        return {
            style:{}, dataset:{}, children:[],
            setAttribute() {},
            append(...children) { this.children.push(...children); },
            replaceChildren(...children) { this.children = children; }
        };
    }
    let notice;
    const context = {
        canvas:{id:'canvas'},
        nodes:savedNodes || [{id:'video', type:'video', apiProvider:'muse-web'}, {id:'ordinary', type:'video'}, output],
        connections:[],
        localStorage:{getItem:key => storage.get(key), setItem:(key, value) => storage.set(key, value)},
        nodesEl:{querySelectorAll:() => []},
        document:{createElement:element, body:{appendChild(el) { notice = el; }}},
        videoProviderOptions:() => '',
        sanitizeVideoNodeProviderModel() {},
        renderVideoBody() {},
        render() {},
        openCanvas:async () => {},
        refreshNodes() {},
        scheduleSave() {},
        outputHasUrl:(node, url) => node.images.some(item => item.url === url),
        computeCascadeOrder:() => ['video', 'ordinary'],
        canvasWorkflowEdges:() => [['video', 'ordinary'], ['ordinary', 'next']],
        computeConnectedWorkflowOrder() { return context.canvasWorkflowEdges().flat(); },
        retryNodeAndDownstream:id => calls.push('retry:' + id),
        outputNodesForSource:() => [],
        uid:prefix => prefix + '-claim',
        addOutputNode() {
            const node = {id:'claimed', type:'output', images:[]};
            context.nodes.push(node);
            return node;
        },
        runVideoNode:id => calls.push('legacy:' + id),
        fetch:async (url, options) => {
            calls.push(url);
            const match = url.match(/\/jobs\/([^/]+)\/cancel$/);
            if (match) {
                assert.equal(options.method, 'POST');
                const job = jobs.find(item => item.job_id === match[1]);
                job.status = 'cancelled';
                return {ok:true, json:async () => ({ok:true, job})};
            }
            if (url.endsWith('/status')) return {ok:true, json:async () => status};
            if (url.endsWith('/open-login')) {
                assert.equal(options.method, 'POST');
                assert.deepEqual(JSON.parse(options.body), {});
                return {ok:true, json:async () => loginStatus};
            }
            assert.equal(options.method, undefined);
            return {ok:true, json:async () => ({ok:true, jobs})};
        },
        setTimeout:() => 0, clearTimeout() {}
    };
    vm.runInNewContext(museScript.replace(/\}\)\(\);\s*$/, 'this.accountUI = {checkAccount, renderAccount}; })();'), context);
    const panel = element();
    async function renderAccount() {
        await context.accountUI.checkAccount();
        context.accountUI.renderAccount(panel);
    }
    return {context, calls, output, notice, panel, renderAccount};
}

test('Muse is excluded from cascade and workflow plans while legacy video remains runnable', async () => {
    const {context, calls, output, notice} = mount();
    assert.equal(context.computeCascadeOrder('ordinary').join(), 'ordinary');
    assert.equal(context.computeCascadeOrder('video').length, 0);
    assert.equal(JSON.stringify(context.canvasWorkflowEdges()), '[["ordinary","next"]]');
    assert.equal(context.computeConnectedWorkflowOrder('ordinary').join(), 'ordinary,next');
    assert.equal(context.computeConnectedWorkflowOrder('video').length, 0);
    await context.retryNodeAndDownstream('video');

    await context.runVideoNode('video', {cascade:true});
    await context.runVideoNode('ordinary');
    await context.openCanvas('canvas');
    await context.openCanvas('canvas');

    assert.deepEqual(calls, [
        'legacy:ordinary',
        '/api/muse-video/jobs?canvas_id=canvas',
        '/api/muse-video/jobs?canvas_id=canvas'
    ]);
    assert.deepEqual(Array.from(output.images, item => item.url), [
        '/output/newer.mp4', '/output/muse_video/done.mp4'
    ]);
    assert.equal(notice.hidden, false);
    assert.equal(notice.children.length, 1);
});

test('Unsent needs_action can be withdrawn through the cancel endpoint', async () => {
    const jobs = [{job_id:'unsent', node_id:'deleted', status:'needs_action', remote_pending:false}];
    const {context, calls, notice} = mount({jobs});
    await context.openCanvas('canvas');
    const buttons = notice.children[0].children.filter(child => child.type === 'button');
    assert.equal(buttons.length, 2);
    assert.equal(buttons[0].textContent, '撤销排队');
    await buttons[0].onclick({stopPropagation() {}});
    assert.ok(calls.includes('/api/muse-video/jobs/unsent/cancel'));
    assert.equal(notice.hidden, true);
});

test('Deleted outputs stay claimable after refresh until claimed or dismissed', async () => {
    const storage = new Map();
    const first = mount({storage});
    await first.context.openCanvas('canvas');
    const refresh = mount({storage, savedNodes:structuredClone(first.context.nodes)});
    await refresh.context.openCanvas('canvas');
    assert.equal(refresh.notice.children.length, 1);
    const buttons = refresh.notice.children[0].children.filter(child => child.type === 'button');
    await buttons[0].onclick({stopPropagation() {}});
    const claimed = mount({storage, savedNodes:structuredClone(refresh.context.nodes)});
    await claimed.context.openCanvas('canvas');
    assert.equal(claimed.notice.hidden, true);
    assert.equal(claimed.context.nodes.find(node => node.id === 'claimed').images[0].url, '/output/muse_video/orphan.mp4');

    const unclaimed = mount({storage, savedNodes:structuredClone(first.context.nodes)});
    await unclaimed.context.openCanvas('canvas');
    const dismiss = unclaimed.notice.children[0].children.filter(child => child.type === 'button')[1];
    await dismiss.onclick({stopPropagation() {}});
    const dismissed = mount({storage, savedNodes:structuredClone(unclaimed.context.nodes)});
    await dismissed.context.openCanvas('canvas');
    assert.equal(dismissed.notice.hidden, true);
});

test('Logged-in Muse account shows no browser or login action', async () => {
    const {panel, renderAccount} = mount({status:{ok:true, logged_in:true, account_label:'My Muse'}});
    await renderAccount();
    assert.match(panel.children[0].textContent, /已登录 · My Muse/);
    assert.deepEqual(panel.children.filter(item => item.type === 'button').map(item => item.textContent), ['刷新账号状态']);
});

test('Logged-out Muse can open login once and clears login action on success', async () => {
    const {panel, renderAccount, context, calls} = mount({status:{ok:true, logged_in:false, needs_login:true}});
    await renderAccount();
    assert.match(panel.children[0].textContent, /未登录 Muse/);
    const button = panel.children.find(item => item.textContent === '打开 Muse 页面');
    assert.ok(button);
    const event = {stopPropagation() {}};
    await Promise.all([button.onclick(event), button.onclick(event)]);
    assert.deepEqual(calls, ['/api/muse-video/status', '/api/muse-video/open-login']);
    context.accountUI.renderAccount(panel);
    assert.match(panel.children[0].textContent, /已登录/);
    assert.deepEqual(panel.children.filter(item => item.type === 'button').map(item => item.textContent), ['刷新账号状态']);
});

test('Browser startup error shows a distinct recovery action', async () => {
    const message = '无法启动或连接 ego-lite 浏览器';
    const {panel, renderAccount} = mount({status:{ok:false, error_code:'browser_unavailable', message}});
    await renderAccount();
    assert.equal(panel.children[0].textContent, message);
    assert.ok(panel.children.some(item => item.textContent === '启动并打开 Muse'));
    assert.ok(!panel.children.some(item => item.textContent === '打开 Muse 页面'));
});
