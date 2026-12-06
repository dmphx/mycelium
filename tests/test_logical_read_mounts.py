"""Pure logical-read projection and actual transport-hook refusals."""
from dataclasses import FrozenInstanceError, replace
import socket
import subprocess
import sys
import unittest

import restore_mounts as module


active = [False]


def transport_guard(event, args):
    if active[0] and event in {'subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.fork',
                              'os.kill', 'os.killpg', 'socket.connect', 'socket.getaddrinfo', 'urllib.Request'}:
        raise PermissionError('logical projection transport refused')


sys.addaudithook(transport_guard)


def row(source, destination, rw=True, **extra):
    return dict(Type='bind', Source=source, Destination=destination,
                RW=rw, Propagation='rprivate', **extra)


class LogicalRead(unittest.TestCase):
    def setUp(self):
        active[0] = True
        self.addCleanup(lambda: active.__setitem__(0, False))
        api = getattr(module, 'LogicalReadMountPlan', None)
        self.assertTrue(callable(api), 'canonical logical-read API required')
        self.live = [row('/storage/data', '/data'), row('/storage/library', '/data/media'),
                     row('/storage/special', '/data/media/special'), row('/unrelated', '/elsewhere')]
        self.plan = api.from_inspect(self.live, helper_prefix='/reader/application')

    def helper(self):
        return [row(b.source, b.destination, b.writable) for b in self.plan.worker_mounts()]

    def test_complete_nested_readonly_views(self):
        self.assertEqual(self.plan.worker_mounts(), (
            module.Bind('/storage/data', '/reader/application/data', False),
            module.Bind('/storage/library', '/reader/application/data/media', False),
            module.Bind('/storage/special', '/reader/application/data/media/special', False)))
        self.plan.validate_helper_projection(self.helper())

    def test_unrelated_live_bind_is_not_projected(self):
        self.assertEqual(len(self.plan.worker_mounts()), 3)
        self.plan.validate_live_mounts(self.live[:-1])

    def test_missing_nested_cannot_read_hidden_data_media(self):
        old = [m for m in self.helper() if m['Destination'] == '/reader/application/data']
        with self.assertRaises(module.MountMismatch): self.plan.validate_helper_projection(old)

    def test_reordered_identical_live_and_helper_pass(self):
        self.plan.validate_live_mounts(list(reversed(self.live)))
        self.plan.validate_helper_projection(list(reversed(self.helper())))

    def test_live_added_removed_changed_refuse(self):
        variants = [self.live[:1], self.live+[row('/new', '/data/new')],
                    [dict(m, Source='/wrong') if m['Destination']=='/data/media' else m for m in self.live],
                    [dict(m, RW=False) if m['Destination']=='/data/media' else m for m in self.live]]
        for mounts in variants:
            with self.subTest(mounts=mounts), self.assertRaises(module.MountMismatch): self.plan.validate_live_mounts(mounts)

    def test_helper_missing_extra_duplicate_source_or_rw_refuse(self):
        for change in ('missing', 'extra', 'duplicate', 'source', 'rw'):
            mounts=self.helper()
            if change=='missing': mounts.pop()
            if change=='extra': mounts.append(row('/foreign','/reader/application/extra',False))
            if change=='duplicate': mounts.append(dict(mounts[0]))
            if change=='source': mounts[1]['Source']='/storage/data/media'
            if change=='rw': mounts[1]['RW']=True
            with self.subTest(change=change), self.assertRaises(module.MountMismatch): self.plan.validate_helper_projection(mounts)

    def test_helper_ancestor_and_root_shadows_refuse(self):
        for dest in ('/reader', '/reader/application', '/'):
            with self.subTest(dest=dest), self.assertRaises(module.MountMismatch):
                self.plan.validate_helper_projection(self.helper()+[row('/foreign',dest,False)])

    def test_volume_tmpfs_and_unsupported_modes_refuse(self):
        for patch in ({'Type':'volume'},{'Type':'tmpfs'},{'Mode':'ro,z'},{'Mode':'rw'},
                      {'Propagation':'rshared'},{'Consistency':'cached'}):
            mounts=self.helper();mounts[1].update(patch)
            with self.subTest(patch=patch), self.assertRaises(module.MountMismatch): self.plan.validate_helper_projection(mounts)

    def test_live_unknown_options_refuse(self):
        for patch in ({'Mode':'ro'},{'Mode':'rw,z'},{'Extra':'unsupported'}):
            mounts=[dict(m) for m in self.live];mounts[0].update(patch)
            with self.subTest(patch=patch), self.assertRaises(module.MountMismatch): module.LogicalReadMountPlan.from_inspect(mounts)

    def test_known_mode_spellings_pass(self):
        mounts=[dict(m,Mode='rw' if m['RW'] else 'ro') for m in self.live]
        self.plan.validate_live_mounts(mounts)
        self.plan.validate_helper_projection([dict(m,Mode='ro') for m in self.helper()])

    def test_duplicate_or_missing_application_root_refuse(self):
        for mounts in ([], self.live[1:], self.live+[self.live[0]], self.live+[self.live[1]]):
            with self.subTest(mounts=mounts), self.assertRaises(module.MountMismatch): module.LogicalReadMountPlan.from_inspect(mounts)

    def test_noncanonical_roots_and_sources_refuse(self):
        for root,prefix in (('/', '/reader'),('/data','/'),('/data','relative'),('/data//','/reader'),('/data','/reader/../other')):
            with self.subTest(root=root,prefix=prefix), self.assertRaises(module.MountMismatch):
                module.LogicalReadMountPlan.from_inspect(self.live,root,prefix)
        mounts=[dict(m) for m in self.live];mounts[0]['Source']='/storage/../other'
        with self.assertRaises(module.MountMismatch): module.LogicalReadMountPlan.from_inspect(mounts)

    def test_direct_constructor_cannot_bypass_scope(self):
        for binds in ((), (module.Bind('/foreign','/elsewhere',True),),
                      tuple(reversed(self.plan.application_binds)), self.plan.application_binds+(self.plan.application_binds[0],)):
            with self.subTest(binds=binds), self.assertRaises(module.MountMismatch):
                module.LogicalReadMountPlan('/data','/reader/application',binds)

    def test_no_physical_or_write_placement_capability(self):
        self.assertFalse(hasattr(self.plan,'physical_roots'))
        self.assertFalse(hasattr(self.plan,'place'))
        self.assertTrue(all(not b.writable for b in self.plan.worker_mounts()))
        with self.assertRaises(FrozenInstanceError): self.plan.helper_prefix='/foreign'
        with self.assertRaises(TypeError): self.plan.worker_mounts(False)

    def test_outside_mounts_need_carrier_whole_namespace_check(self):
        # Projection success explicitly does not qualify unrelated capabilities.
        other=row('/private/output','/outputs',True)
        self.plan.validate_helper_projection(self.helper()+[other])
        self.assertNotIn(other['Destination'],[b.destination for b in self.plan.worker_mounts()])

    def test_transport_hook_refuses_real_commands_and_without_ci_lookup(self):
        for command in (['ssh','fixture.invalid','true'],['docker','ps']):
            with self.subTest(command=command), self.assertRaisesRegex(PermissionError,'^logical projection transport refused$'):
                subprocess.run(command)
        plugin=sys.modules.get('tools.ci_offline_guard')
        lookup=plugin._real_getaddrinfo if plugin is not None else socket.getaddrinfo
        with self.assertRaisesRegex(PermissionError,'^logical projection transport refused$'): lookup('provider.invalid',443)


if __name__=='__main__': unittest.main(verbosity=2)
