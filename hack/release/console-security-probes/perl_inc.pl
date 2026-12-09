use strict;
use warnings;
die "Unexpected Perl loader override\n" if $ENV{PERL5OPT} || $ENV{PERL5LIB} || $ENV{PERLLIB};
print "$^X\n";
for my $path (@INC) {
    die "Unresolved dynamic Perl include path\n" if ref($path) || $path !~ m{^/} || $path =~ /[\r\n\0]/;
    print "$path\n";
}
